"""Collect VRAM-holding processes by scanning /proc/<pid>/fdinfo for drm-memory-vram."""

from __future__ import annotations

import os
from dataclasses import dataclass

_GPU_FD_MARKERS = ("/dev/dri/", "/dev/kfd")

_DESKTOP_COMMS = frozenset(
    {"plasmashell", "kwin", "kwin_wayland", "Xwayland", "kded", "kded6", "systemsettings", "ksmserver"}
)

_JOB_ENV_PREFIX = "GPU_WAITING_ROOM_JOB="


@dataclass
class ProcInfo:
    pid: int
    comm: str
    cmdline: str
    vram_kib: int
    klass: str
    job_id: str | None
    managed: bool
    gtt_kib: int = 0


def classify(comm: str, cmdline: str) -> str:
    comm_l = comm.casefold()
    cmdline_l = cmdline.casefold()
    if "comfy" in cmdline_l or "comfy" in comm_l:
        return "comfyui"
    if "llama-server" in cmdline_l or "llama-server" in comm_l:
        return "llama-server"
    if ("max" in cmdline_l and "serve" in cmdline_l) or ("max" in comm_l and "serve" in comm_l):
        return "max serve"
    if "ollama" in cmdline_l or "ollama" in comm_l:
        return "ollama"
    if "python" in comm_l and "torch" in cmdline_l:
        return "python-torch"
    if comm in _DESKTOP_COMMS:
        return "desktop"
    return "other"


def _has_gpu_fd(proc_dir: str, pid_entry: str) -> bool:
    fd_dir = os.path.join(proc_dir, pid_entry, "fd")
    try:
        with os.scandir(fd_dir) as it:
            for fd_entry in it:
                try:
                    target = os.readlink(fd_entry.path)
                except OSError:
                    continue
                if any(marker in target for marker in _GPU_FD_MARKERS):
                    return True
    except OSError:
        return False
    return False


def _read_comm(proc_dir: str, pid_entry: str) -> str:
    try:
        with open(os.path.join(proc_dir, pid_entry, "comm")) as f:
            return f.read().strip()
    except OSError:
        return ""


def _read_cmdline(proc_dir: str, pid_entry: str) -> str:
    try:
        with open(os.path.join(proc_dir, pid_entry, "cmdline"), "rb") as f:
            raw = f.read()
    except OSError:
        return ""
    return raw.replace(b"\x00", b" ").decode("utf-8", "replace").strip()


def _read_job_id(proc_dir: str, pid_entry: str) -> str | None:
    try:
        with open(os.path.join(proc_dir, pid_entry, "environ"), "rb") as f:
            raw = f.read()
    except OSError:
        return None
    for token in raw.split(b"\x00"):
        text = token.decode("utf-8", "replace")
        if text.startswith(_JOB_ENV_PREFIX):
            return text[len(_JOB_ENV_PREFIX) :]
    return None


def _sum_vram_kib(proc_dir: str, pid_entry: str, key_prefix: str = "drm-memory-vram") -> int:
    """Sum drm-memory-vram across this pid's fdinfo files.

    Multiple fds can share one drm-client-id (e.g. dup'd fds, or several
    fds opened against the same DRM client); count each client once so
    VRAM isn't inflated by fd count. Entries with no client id (or the
    old synthetic test fixtures) fall back to summing directly.
    """
    fdinfo_dir = os.path.join(proc_dir, pid_entry, "fdinfo")
    total = 0
    clients: dict[str, int] = {}
    try:
        entries = list(os.scandir(fdinfo_dir))
    except OSError:
        return 0
    for entry in entries:
        try:
            with open(entry.path) as f:
                text = f.read()
        except OSError:
            continue
        entry_vram = 0
        client_id = None
        for line in text.splitlines():
            key, _, value = line.partition(":")
            key = key.strip()
            value = value.strip()
            if key == "drm-client-id":
                client_id = value
            elif key.startswith(key_prefix):
                if value.endswith("KiB"):
                    value = value[: -len("KiB")].strip()
                try:
                    entry_vram += int(value)
                except ValueError:
                    continue
        if client_id is not None:
            clients[client_id] = max(clients.get(client_id, 0), entry_vram)
        else:
            total += entry_vram
    return total + sum(clients.values())


def scan(proc_root: str = "/proc") -> list[ProcInfo]:
    """Scan proc_root for processes holding VRAM via drm-memory-vram fdinfo accounting.

    Cost guard: fdinfo is only read for pids that hold an open fd pointing at
    /dev/dri/* or /dev/kfd; fdinfo of non-GPU processes is skipped entirely.
    """
    results: list[ProcInfo] = []
    try:
        pid_entries = [e.name for e in os.scandir(proc_root) if e.name.isdigit()]
    except OSError:
        return results

    for pid_entry in pid_entries:
        if not _has_gpu_fd(proc_root, pid_entry):
            continue
        vram_kib = _sum_vram_kib(proc_root, pid_entry)
        if vram_kib <= 0:
            continue
        comm = _read_comm(proc_root, pid_entry)
        cmdline = _read_cmdline(proc_root, pid_entry)
        job_id = _read_job_id(proc_root, pid_entry)
        results.append(
            ProcInfo(
                pid=int(pid_entry),
                comm=comm,
                cmdline=cmdline,
                vram_kib=vram_kib,
                gtt_kib=_sum_vram_kib(proc_root, pid_entry, "drm-memory-gtt"),
                klass=classify(comm, cmdline),
                job_id=job_id,
                managed=job_id is not None,
            )
        )

    results.sort(key=lambda p: p.vram_kib, reverse=True)
    return results
