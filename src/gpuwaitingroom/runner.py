"""Launch, supervise and kill job process groups."""

from __future__ import annotations

import os
import signal
import subprocess
import time
from pathlib import Path

from gpuwaitingroom.config import DEFAULT_GPU_ENV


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
    return bool(pids_in_group(pgid))


def pid_alive(pid: int) -> bool:
    return (Path("/proc") / str(pid)).exists()


def launch(spec, job_id: str, run_dir: Path) -> subprocess.Popen:
    """Start spec.cmd in a fresh process group with merged GPU env.

    spec.env wins over DEFAULT_GPU_ENV; the job marker always wins.
    """
    env = os.environ | DEFAULT_GPU_ENV | spec.env
    env["GPU_WAITING_ROOM_JOB"] = job_id
    cwd = spec.cwd or None
    stdout = (run_dir / "stdout.log").open("ab")
    stderr = (run_dir / "stderr.log").open("ab")
    try:
        return subprocess.Popen(
            spec.cmd, start_new_session=True, cwd=cwd, env=env,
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
