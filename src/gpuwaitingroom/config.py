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
RECLAIM_SLACK_MB = 512
RECLAIM_SLACK_BYTES = RECLAIM_SLACK_MB * 1024 * 1024
THERMAL_MAX_MILLI = 90_000  # edge temp in millidegrees; --thermal-max-c overrides
LEASE_DEFAULT_TTL_S = 30.0
COMFY_PORT = 8188

DEFAULT_GPU_ENV = {
    "HSA_OVERRIDE_GFX_VERSION": "11.0.0",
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


def state_file() -> Path:
    """Phase 6 widget feed: $XDG_RUNTIME_DIR/gpu-waiting-room/state.json"""
    return xdg_runtime_dir() / "gpu-waiting-room" / "state.json"


STATE_WRITE_S = 2.0


def default_state_json() -> Path:
    return xdg_runtime_dir() / "gpu-waiting-room" / "state.json"

# declared VRAM for a shared job with no --vram and no fingerprint history
DEFAULT_DECLARED_GB = 8.0
