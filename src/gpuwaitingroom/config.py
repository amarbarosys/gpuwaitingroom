"""Paths, defaults, env overrides. No third-party deps."""

from __future__ import annotations

import os
from pathlib import Path

# Tunables (CLAUDE-visible knobs; daemon flags override where noted)
TICK_S = 0.5
SAMPLE_INTERVAL_S = 2.0
RING_MINUTES = 5
IDLE_REMEASURE_S = 60.0
RECLAIM_TIMEOUT_S = 30.0
STRAGGLER_GRACE_S = 5.0  # SIGTERM -> SIGKILL for processes a finished job left running
RECLAIM_SLACK_MB = 512
RECLAIM_SLACK_BYTES = RECLAIM_SLACK_MB * 1024 * 1024
THERMAL_MAX_MILLI = 90_000  # edge temp in millidegrees; --thermal-max-c overrides
IDLE_BUSY_PCT = 5            # gpu_busy_percent below this counts as held idle
IDLE_FLAG_MIN = 10.0         # flag a running job idle this long; --idle-flag-min overrides

CPU_RESERVE_THREADS = 2.0   # kept free for the desktop; --cpu-reserve-threads overrides
CPU_RESERVE_GB = 8.0        # RAM kept free for the desktop; --cpu-reserve-gb overrides
DEFAULT_CPU_CORES = 1.0     # cpu-room job with no --cores
DEFAULT_CPU_MEM_GB = 1.0    # cpu-room job with no --mem
MEM_HEADROOM_GB = 2.0       # admit only while free RAM exceeds the job's --mem by this
PSS_INTERVAL_S = 30.0       # per-job PSS (smaps_rollup, slow on big processes) this often

DEFAULT_GPU_ENV = {
    "HIP_VISIBLE_DEVICES": "0",
    "ROCR_VISIBLE_DEVICES": "0",
}


def xdg_runtime_dir() -> Path:
    return Path(os.environ.get("XDG_RUNTIME_DIR") or (Path.home() / ".local" / "run"))


def default_state_dir() -> Path:
    base = Path(os.environ.get("XDG_STATE_HOME") or (Path.home() / ".local" / "state"))
    return base / "gpuwaitingroom"


def default_socket() -> Path:
    env = os.environ.get("GPUWR_SOCKET")
    if env:
        return Path(env)
    return xdg_runtime_dir() / "gpu-waiting-room.sock"


def default_db() -> Path:
    env = os.environ.get("GPUWR_DB")
    if env:
        return Path(env)
    return default_state_dir() / "jobs.db"


def default_runs_dir() -> Path:
    env = os.environ.get("GPUWR_RUNS")
    if env:
        return Path(env)
    return default_state_dir() / "runs"


STATE_WRITE_S = 2.0


def default_state_json() -> Path:
    return xdg_runtime_dir() / "gpu-waiting-room" / "state.json"

# declared VRAM for a shared job with no --vram and no fingerprint history
# a shared job is a resident (an exclusive job may join it) when it has no --timeout or one above this
RESIDENT_MIN_S = 2 * 3600
DEFAULT_DECLARED_GB = 2.0  # was 8: an engine check holds 0.24 GB; 8 blocked packing
# at most this many GPU jobs (residents and leases included) at once: 4+ co-running HIP processes gave NaN, page faults
# and silent wrong values on the XTX (mojo-baro eval-flake report 2026-11-21); 2 measured clean (Brain OS note)
MAX_ACTIVE_JOBS = int(os.environ.get("GPUWR_MAX_ACTIVE", "2"))
# kill-and-requeue preemption: a waiter that has waited this long may stop a running --preemptible job (SIGTERM, grace,
# SIGKILL); the stopped job goes back to waiting with its spec. After MAX_PREEMPTIONS it is left alone, so no thrash.
PREEMPT_WAIT_S = float(os.environ.get("GPUWR_PREEMPT_WAIT_S", "600"))
MAX_PREEMPTIONS = 3
PREEMPT_MIN_RUN_S = 300.0  # a job that started less than this ago is not a victim (a fresh start is not thrown away)
# low-use downgrade: an exclusive job under LOW_USE_BUSY_PCT % GPU busy for LOW_USE_S while others wait becomes shared
LOW_USE_S = float(os.environ.get("GPUWR_LOW_USE_S", "300"))
LOW_USE_BUSY_PCT = 40
# small-job join: a job predicted to end within SMALL_WALL_S that declares at most SMALL_VRAM_GB may start beside ANY
# running job (shared or not) when the MEASURED free VRAM covers it plus SMALL_MARGIN_GB; never beside a --timed job
SMALL_WALL_S = 300.0
SMALL_VRAM_GB = 4.0
SMALL_MARGIN_GB = 2.0
