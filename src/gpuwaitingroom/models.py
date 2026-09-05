"""Domain models: job specs, job rows, events, state constants."""

from __future__ import annotations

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

MAX_PRIORITY = 100
MIN_PRIORITY = 0


@dataclass
class JobSpec:
    """Client-supplied job description (serialized to spec.json / DB as JSON)."""

    cmd: list[str] = field(default_factory=list)
    kind: str = "job"  # job | lease
    priority: int = 0
    estimated_vram_gb: float | None = None
    timeout_s: float | None = None
    cwd: str | None = None
    env: dict[str, str] = field(default_factory=dict)
    client: str = "cli"
    preemptible: bool = False
    shared: bool = False  # may co-run with other shared jobs when declared VRAM fits
    deadline: float | None = None
    after: str | None = None
    after_success: bool = False
    cois_task: str | None = None
    # lease fields
    lease_holder: str | None = None
    target_service: str | None = None
    heartbeat_ttl_s: float | None = None

    @classmethod
    def from_dict(cls, obj: dict[str, Any]) -> "JobSpec":
        return cls(**{k: v for k, v in obj.items() if k in cls.__dataclass_fields__})

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def validate(self) -> str | None:
        """Return an error string, or None when the spec is acceptable."""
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

    def effective_priority(self, now: float | None = None, boost: int = 0) -> int:
        from gpuwaitingroom.scheduler import effective_priority

        return effective_priority(self, now) + boost

    @property
    def is_terminal(self) -> bool:
        return self.state in TERMINAL


@dataclass
class Event:
    id: int
    job_id: str
    ts: float
    state: str
    msg: str
