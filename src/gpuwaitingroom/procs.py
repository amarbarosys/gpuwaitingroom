"""Collect VRAM-holding processes by scanning /proc/<pid>/fdinfo for drm-memory-vram."""

from __future__ import annotations

import os
import time
from dataclasses import dataclass

_GPU_FD_MARKERS = ("/dev/dri/", "/dev/kfd")
# a pid seen without a GPU fd is re-checked this often when scan() gets an fd_cache
GPU_FD_RECHECK_S = 10.0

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


def _has_kfd(proc_dir: str, pid_entry: str) -> bool:
    """True when the process holds /dev/kfd, the compute device (ROCm, HIP, OpenCL)."""
    try:
        with os.scandir(os.path.join(proc_dir, pid_entry, "fd")) as it:
            for fd_entry in it:
                try:
                    if os.readlink(fd_entry.path).endswith("/dev/kfd"):
                        return True
                except OSError:
                    continue
    except OSError:
        pass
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


_UNIT_KIB = {"": 1 / 1024, "B": 1 / 1024, "KiB": 1, "MiB": 1024, "GiB": 1024**2}


def _parse_kib(value: str) -> int | None:
    """"127904 KiB" / "3 MiB" / "0" -> KiB."""
    num, _, unit = value.strip().partition(" ")
    try:
        return int(int(num) * _UNIT_KIB[unit.strip()])
    except (ValueError, KeyError):
        return None


def _client_memory(text: str, region: str) -> tuple[str | None, str | None, int]:
    """(pdev, client id, KiB in region) for one DRM fdinfo file.

    amdgpu reports drm-total-<region> (every BO the client holds) next to the
    legacy drm-memory-<region>, which equals drm-resident-<region>: measured
    2026-09-16 on the 7900 XTX, a ghostty client showed 30 GiB resident on a
    24 GiB card against 125 MiB total, and summing resident over all clients
    gave 54 GiB while mem_info_vram_used said 9.9 GiB (drm-total: 9.8 GiB).
    Use drm-total when present, fall back to drm-memory-<region>*.
    """
    fields: dict[str, str] = {}
    for line in text.splitlines():
        key, _, value = line.partition(":")
        fields[key.strip()] = value.strip()
    total = f"drm-total-{region}"
    if total in fields:
        kib = _parse_kib(fields[total]) or 0
    else:
        kib = sum(_parse_kib(v) or 0 for k, v in fields.items()
                  if k.startswith(f"drm-memory-{region}"))
    return fields.get("drm-pdev"), fields.get("drm-client-id"), kib


def _gpu_memory_kib(proc_dir: str, pid_entry: str, seen: set, pdev: str | None) -> tuple[int, int]:
    """(VRAM KiB, GTT KiB) for one pid, counting each DRM client once.

    Several fds (dup'd, or inherited across fork) can share a client id; `seen`
    holds (pdev, client id) pairs already counted for earlier pids. With
    `pdev` set, clients of other GPUs (the iGPU) are skipped. Entries with no
    client id (synthetic fixtures) are summed as they are.
    """
    fdinfo_dir = os.path.join(proc_dir, pid_entry, "fdinfo")
    vram = gtt = 0
    try:
        entries = list(os.scandir(fdinfo_dir))
    except OSError:
        return 0, 0
    for entry in entries:
        try:
            with open(entry.path) as f:
                text = f.read()
        except OSError:
            continue
        if "drm-" not in text:  # most fds of a GPU process are not DRM clients: skip the parse
            continue
        client_pdev, client_id, v = _client_memory(text, "vram")
        if pdev is not None and client_pdev is not None and client_pdev != pdev:
            continue
        if client_id is not None:
            if (client_pdev, client_id) in seen:
                continue
            seen.add((client_pdev, client_id))
        vram += v
        gtt += _client_memory(text, "gtt")[2]
    return vram, gtt


def scan(proc_root: str = "/proc", pdev: str | None = None,
         fd_cache: dict[int, tuple[float, bool]] | None = None) -> list[ProcInfo]:
    """Scan proc_root for processes holding VRAM via DRM fdinfo accounting.

    `pdev` (PCI address, e.g. "0000:03:00.0") limits the scan to one GPU.
    Cost guard: fdinfo is only read for pids that hold an open fd pointing at
    /dev/dri/* or /dev/kfd; fdinfo of non-GPU processes is skipped entirely.
    `fd_cache` (pid -> (monotonic, holds GPU fd), kept by the caller across scans)
    skips the fd walk of a pid found without a GPU fd for GPU_FD_RECHECK_S: the walk
    readlinks every fd of every process and was most of the daemon's idle CPU.
    """
    results: list[ProcInfo] = []
    try:
        pid_entries = sorted((e.name for e in os.scandir(proc_root) if e.name.isdigit()), key=int)
    except OSError:
        return results

    seen: set = set()
    now = time.monotonic()
    if fd_cache is not None:
        live = {int(e) for e in pid_entries}
        for gone in [k for k in fd_cache if k not in live]:
            del fd_cache[gone]
    for pid_entry in pid_entries:
        if fd_cache is not None:
            hit = fd_cache.get(int(pid_entry))
            if hit is not None and not hit[1] and now - hit[0] < GPU_FD_RECHECK_S:
                continue
            has = _has_gpu_fd(proc_root, pid_entry)
            fd_cache[int(pid_entry)] = (now, has)
            if not has:
                continue
        elif not _has_gpu_fd(proc_root, pid_entry):
            continue
        vram_kib, gtt_kib = _gpu_memory_kib(proc_root, pid_entry, seen, pdev)
        if vram_kib <= 0:
            continue
        comm = _read_comm(proc_root, pid_entry)
        cmdline = _read_cmdline(proc_root, pid_entry)
        job_id = _read_job_id(proc_root, pid_entry)
        klass = classify(comm, cmdline)
        if klass == "other" and not _has_kfd(proc_root, pid_entry):
            klass = "desktop"  # display client only (a browser, a chat app): nothing the queue should own
        results.append(
            ProcInfo(
                pid=int(pid_entry),
                comm=comm,
                cmdline=cmdline,
                vram_kib=vram_kib,
                gtt_kib=gtt_kib,
                klass=klass,
                job_id=job_id,
                managed=job_id is not None,
            )
        )

    results.sort(key=lambda p: p.vram_kib, reverse=True)
    return results


def job_of(pid: int, proc_root: str = "/proc") -> str | None:
    """Job id a process is tagged with (GPU_WAITING_ROOM_JOB in its environment), or None."""
    return _read_job_id(proc_root, str(pid))


def job_pids(job_id: str, proc_root: str = "/proc") -> list[int]:
    """Every process still carrying GPU_WAITING_ROOM_JOB=job_id.

    The environment survives setsid and reparenting, so this finds a server the
    job detached from its process group, which killpg never reaches.
    """
    try:
        entries = [e.name for e in os.scandir(proc_root) if e.name.isdigit()]
    except OSError:
        return []
    return sorted(int(e) for e in entries if _read_job_id(proc_root, e) == job_id)


def signal_job(job_id: str, sig: int, proc_root: str = "/proc") -> list[int]:
    """Send sig to every process tagged with job_id; returns the pids signalled."""
    sent = []
    for pid in job_pids(job_id, proc_root):
        try:
            os.kill(pid, sig)
            sent.append(pid)
        except (ProcessLookupError, PermissionError):
            pass
    return sent
