"""Domain models: job specs, job rows, events, state constants."""

from __future__ import annotations

import signal
import time
from dataclasses import asdict, dataclass, field
from typing import Any

# Job states
WAITING = "waiting"
STARTING = "starting"
RUNNING = "running"
RECLAIMING = "reclaiming"
SUCCEEDED = "succeeded"
FAILED = "failed"
CANCELLED = "cancelled"

TERMINAL = frozenset({SUCCEEDED, FAILED, CANCELLED})
ACTIVE = frozenset({STARTING, RUNNING, RECLAIMING})

# Why a job ended (jobs.cause). Daemon-initiated kills (cancel, timeout) are
# known exactly; everything else is read from the exit status.
CAUSE_OK = "ok"
CAUSE_EXIT = "exit"                # non-zero exit, no signal involved
CAUSE_CANCELLED = "cancelled"      # error names who: "cancelled by <client>"
CAUSE_TIMEOUT = "timeout"          # the daemon's own --timeout kill
CAUSE_OOM = "oom"                  # SIGKILL while the cgroup's oom_kill counter rose
CAUSE_SIGNAL = "signal"            # killed by a signal the daemon did not send
CAUSE_DAEMON_RESTART = "daemon-restart"
CAUSE_SPAWN_FAILED = "spawn-failed"
CAUSE_DEPENDENCY = "dependency-failed"
CAUSE_PREEMPTED = "preempted"      # stopped for a waiter; the row goes back to waiting, not terminal
CAUSE_UNKNOWN = "unknown"        # re-attached job exited while the daemon was away

ROOMS = ("gpu", "cpu")

MAX_PRIORITY = 100
MIN_PRIORITY = 0


@dataclass
class JobSpec:
    """Client-supplied job description (serialized to spec.json / DB as JSON)."""

    cmd: list[str] = field(default_factory=list)
    kind: str = "job"  # job | lease
    room: str = "gpu"  # gpu | cpu: which budget admits it
    cores: float | None = None  # cpu room: threads declared (and capped at)
    mem_gb: float | None = None  # cpu room: RAM declared (and capped at)
    priority: int = 0
    estimated_vram_gb: float | None = None
    timeout_s: float | None = None
    cwd: str | None = None
    env: dict[str, str] = field(default_factory=dict)
    client: str = "cli"
    preemptible: bool = False
    shared: bool = False  # may co-run with other shared jobs when declared VRAM fits
    timed: bool = False  # host-timed gpu job: the cpu room admits nothing while it is active
    exclusive: bool = False  # --exclusive: timed stint, never shared, preempted or downgraded (implies timed)
    deadline: float | None = None
    after: str | None = None
    after_success: bool = False
    cois_task: str | None = None
    override: str | None = None  # label; bypasses a GPU hold when set
    label: str | None = None  # human title shown instead of the command
    origin: dict[str, Any] = field(default_factory=dict)  # who launched it (origin.collect)
    # lease fields
    lease_holder: str | None = None
    target_service: str | None = None
    heartbeat_ttl_s: float | None = None

    @classmethod
    def from_dict(cls, obj: dict[str, Any]) -> "JobSpec":
        return cls(**{k: v for k, v in obj.items() if k in cls.__dataclass_fields__})

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def pinned(self) -> bool:
        """Marked as a timed or exclusive stint (flag, label word or GPUWR_EXCLUSIVE env): the daemon
        never downgrades it to shared and never preempts it."""
        label = (self.label or "").lower()
        return (self.exclusive or self.timed or "timed" in label or "exclusive" in label
                or self.env.get("GPUWR_EXCLUSIVE", "").lower() in ("1", "true", "yes"))

    def flag_conflict(self) -> str | None:
        if self.exclusive and (self.shared or self.preemptible):
            return "exclusive cannot be shared or preemptible (it is a timed stint that nothing joins or stops)"
        return None

    def validate(self) -> str | None:
        """Return an error string, or None when the spec is acceptable."""
        if self.flag_conflict():
            return self.flag_conflict()
        if self.room not in ROOMS:
            return f"unknown room: {self.room} (want {' or '.join(ROOMS)})"
        if self.room == "cpu" and self.kind != "job":
            return "the cpu room takes kind=job only"
        for name in ("cores", "mem_gb"):
            v = getattr(self, name)
            if v is not None and v <= 0:
                return f"{name} must be positive"
        if not MIN_PRIORITY <= self.priority <= MAX_PRIORITY:
            return f"priority out of range {MIN_PRIORITY}..{MAX_PRIORITY}"
        if self.kind == "job":
            if not self.cmd:
                return "cmd required for kind=job"
            if not all(isinstance(c, str) and c for c in self.cmd):
                return "cmd must be a non-empty list of strings"
        elif self.kind == "lease":
            if not self.lease_holder:
                return "lease_holder required for kind=lease"
            if not self.target_service:
                return "target_service required for kind=lease"
        else:
            return f"unknown kind: {self.kind}"
        if self.timeout_s is not None and self.timeout_s <= 0:
            return "timeout_s must be positive"
        if self.deadline is not None and self.deadline < time.time():
            return "deadline is in the past"
        return None


@dataclass
class Job:
    """One queue row. Column snapshot plus parsed spec."""

    id: str
    kind: str
    state: str
    priority: int
    submitted_at: float
    spec: JobSpec = field(default_factory=JobSpec)
    started_at: float | None = None
    ended_at: float | None = None
    pid: int | None = None
    pgid: int | None = None
    exit_code: int | None = None
    error: str | None = None
    run_dir: str | None = None
    end_state: str | None = None  # terminal state to enter after reclaim
    fingerprint: str | None = None
    peak_vram_gb: float | None = None
    wall_s: float | None = None
    cause: str | None = None
    mean_busy_pct: float | None = None  # GPU busy % averaged over samples while running
    idle_s: float | None = None         # seconds held with busy % under IDLE_BUSY_PCT
    cpu_s: float | None = None          # CPU seconds used by the job's process group
    peak_rss_gb: float | None = None    # largest resident set of the process group
    energy_wh: float | None = None      # share of CPU package energy (RAPL x CPU share), approximate
    lact_profile: str | None = None     # caps read back when the job started (telemetry.caps)
    sclk_max_mhz: int | None = None
    mclk_max_mhz: int | None = None
    power_cap_w: float | None = None
    preemptions: int | None = None      # times the daemon stopped it for a waiter and requeued it

    @property
    def end_cause(self) -> str | None:
        """Recorded cause; rows finished before causes existed get one derived
        from state, error and exit code."""
        if self.cause or self.state not in TERMINAL:
            return self.cause
        err = self.error or ""
        if self.state == CANCELLED:
            return CAUSE_CANCELLED
        if self.state == SUCCEEDED:
            return CAUSE_OK
        if err == "timeout":
            return CAUSE_TIMEOUT
        if err.startswith("daemon restart"):
            return CAUSE_DAEMON_RESTART
        if err.startswith("spawn failed") or err.startswith("cannot create run dir"):
            return CAUSE_SPAWN_FAILED
        if err == "dependency failed":
            return CAUSE_DEPENDENCY
        if self.exit_code is not None and signal_of(self.exit_code):
            return CAUSE_SIGNAL
        return CAUSE_EXIT


def signal_of(exit_code: int) -> str | None:
    """Signal name behind an exit status: -N from Popen (the leader was killed)
    or 128+N from a shell whose child was. None for an ordinary exit."""
    n = -exit_code if exit_code < 0 else exit_code - 128 if 128 < exit_code < 160 else 0
    try:
        return signal.Signals(n).name if n else None
    except ValueError:
        return None


@dataclass
class Event:
    id: int
    job_id: str
    ts: float
    state: str
    msg: str
