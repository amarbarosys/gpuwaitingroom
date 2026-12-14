"""Launch, supervise and kill job process groups."""

from __future__ import annotations

import os
import signal
import subprocess
import time
from pathlib import Path

from gpuwaitingroom.config import DEFAULT_CPU_CORES, DEFAULT_CPU_MEM_GB, DEFAULT_GPU_ENV
from gpuwaitingroom.progress import PROGRESS_FILE


def _parse_stat(stat: str) -> dict[str, int] | None:
    """/proc/<pid>/stat fields: split after the comm ')' (comm may contain it)."""
    close = stat.rfind(")")
    if close < 0:
        return None
    rest = stat[close + 2:].split()
    try:
        return {
            "state": rest[0],
            "ppid": int(rest[1]),
            "pgrp": int(rest[2]),
        }
    except (IndexError, ValueError):
        return None


def _proc_scan() -> dict[int, dict[str, int]]:
    """pid -> {state, ppid, pgrp} for every numeric /proc entry (best effort)."""
    out: dict[int, dict[str, int]] = {}
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            stat = (Path("/proc") / name / "stat").read_text(errors="ignore")
        except OSError:
            continue
        parsed = _parse_stat(stat)
        if parsed:
            out[int(name)] = parsed
    return out


def pids_in_group(pgid: int) -> list[int]:
    return [pid for pid, s in _proc_scan().items() if s["pgrp"] == pgid]


def pgid_alive(pgid: int) -> bool:
    """A live member in the group. Zombies do not count: they hold no memory or fds,
    and an unreaped leader zombie kept stop_group waiting out its whole grace."""
    return any(s["pgrp"] == pgid and s["state"] != "Z" for s in _proc_scan().values())


def pid_alive(pid: int) -> bool:
    """True for a live process; a zombie (exited, not yet reaped) is dead."""
    try:
        stat = (Path("/proc") / str(pid) / "stat").read_text(errors="ignore")
    except OSError:
        return False
    parsed = _parse_stat(stat)
    return parsed is not None and parsed["state"] != "Z"


def oom_kill_count(proc_self: str = "/proc/self/cgroup",
                   cgroup_root: str = "/sys/fs/cgroup") -> int | None:
    """oom_kill counter of the daemon's cgroup v2 (jobs inherit it); None
    when unreadable. Counts kills by any OOM killer inside the cgroup."""
    try:
        rel = Path(proc_self).read_text().strip().split("::", 1)[1]
        text = (Path(cgroup_root) / rel.lstrip("/") / "memory.events").read_text()
    except (OSError, IndexError):
        return None
    for line in text.splitlines():
        key, _, value = line.partition(" ")
        if key == "oom_kill":
            return int(value)
    return None


def scope_unit(job_id: str) -> str:
    return f"gwr-{job_id}.scope"


def scoped(spec) -> bool:
    """Runs in a capped scope: every cpu-room job, and a gpu job that declared --mem."""
    return spec.room == "cpu" or spec.mem_gb is not None


def scope_prefix(spec, job_id: str) -> list[str]:
    """systemd-run wrapper capping a job at what it declared.

    --scope execs the command in place, so the Popen pid is the job itself and
    its exit status passes through. Swap is capped at 0 so a job over its
    --mem is OOM-killed (cause `oom`) instead of paging the desktop out: the
    2026-10-06 freezes were ComfyUI and a profiler eating RAM and swap. The
    user manager delegates cpu and memory, not cpuset: no core pinning. gpu
    jobs get the memory cap only, never a CPU quota."""
    mem = spec.mem_gb or DEFAULT_CPU_MEM_GB
    cpu = (["-p", f"CPUQuota={round((spec.cores or DEFAULT_CPU_CORES) * 100)}%"]
           if spec.room == "cpu" else [])
    return ["systemd-run", "--user", "--scope", "--quiet", f"--unit={scope_unit(job_id)}",
            *cpu, "-p", f"MemoryMax={int(mem * 1024**3)}", "-p", "MemorySwapMax=0", "--"]


def scope_result(job_id: str) -> str | None:
    """Result of a finished job's scope ("oom-kill", "success", ...), then
    reset it: a failed scope otherwise lingers until reset-failed."""
    unit = scope_unit(job_id)
    try:
        out = subprocess.run(["systemctl", "--user", "show", unit, "-p", "Result", "--value"],
                             capture_output=True, text=True, timeout=5)
        subprocess.run(["systemctl", "--user", "reset-failed", unit],
                       capture_output=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() or None


def launch(spec, job_id: str, run_dir: Path) -> subprocess.Popen:
    """Start spec.cmd in a fresh process group with merged GPU env.

    spec.env wins over DEFAULT_GPU_ENV (gpu room only); the job marker and
    progress path always win. Scoped jobs (see scoped) run inside a capped scope.
    """
    env = os.environ | (DEFAULT_GPU_ENV if spec.room == "gpu" else {}) | spec.env
    env["GPU_WAITING_ROOM_JOB"] = job_id
    env["GPU_WAITING_ROOM_PROGRESS"] = str(run_dir / PROGRESS_FILE)
    cwd = spec.cwd or None
    cmd = (scope_prefix(spec, job_id) if scoped(spec) else []) + spec.cmd
    stdout = (run_dir / "stdout.log").open("ab")
    stderr = (run_dir / "stderr.log").open("ab")
    try:
        return subprocess.Popen(
            cmd, start_new_session=True, cwd=cwd, env=env,
            stdout=stdout, stderr=stderr,
        )
    except BaseException:
        stdout.close()
        stderr.close()
        raise


def stop_group(pgid: int, grace_s: float = 10.0, kill_s: float = 5.0) -> list[int]:
    """SIGTERM the group, wait grace_s, SIGKILL, confirm dead.

    Returns any pids still carrying the pgid (unlikely zombies) — callers
    reaping children should waitpid after this returns.
    """
    if not pgid_alive(pgid):
        return []
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return []
    deadline = time.monotonic() + grace_s
    while time.monotonic() < deadline and pgid_alive(pgid):
        time.sleep(0.05)
    if pgid_alive(pgid):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        deadline = time.monotonic() + kill_s
        while time.monotonic() < deadline and pgid_alive(pgid):
            time.sleep(0.05)
    return pids_in_group(pgid)
