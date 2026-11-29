"""Scheduling policy: aging, starvation resolution, transition table."""

from __future__ import annotations

import time
from collections.abc import Iterable

from gpuwaitingroom.db import DB, IllegalTransition
from gpuwaitingroom.models import (ACTIVE, CANCELLED, FAILED, RECLAIMING,
                                   RUNNING, STARTING, SUCCEEDED, WAITING, Job)

AGE_STEP_S = 60.0
AGE_CAP = 50
# Short jobs first: points by predicted wall seconds (history, else --timeout).
# Below AGE_CAP, so a long job still reaches the head within ~20 min of waiting.
SMALL_BONUS = ((60.0, 40), (300.0, 30), (900.0, 15))

# The only legal state moves. Leaving `running` always passes through
# `reclaiming`; `starting` can fail directly on a spawn error.
TRANSITIONS: dict[str, frozenset[str]] = {
    WAITING: frozenset({STARTING, CANCELLED}),
    STARTING: frozenset({RUNNING, FAILED}),
    RUNNING: frozenset({RECLAIMING}),
    RECLAIMING: frozenset({SUCCEEDED, FAILED, CANCELLED, WAITING}),  # WAITING: preempted, requeued
}


def can_transition(state: str, to: str) -> bool:
    return to in TRANSITIONS.get(state, frozenset())


def effective_priority(job: Job, now: float | None = None) -> int:
    """Base priority aged up to AGE_CAP: ~1 point per AGE_STEP_S of waiting."""
    now = time.time() if now is None else now
    age_s = max(0.0, now - job.submitted_at)
    return job.priority + min(AGE_CAP, int(age_s // AGE_STEP_S))


def small_bonus(wall_s: float | None) -> int:
    if wall_s is None:
        return 0
    return next((pts for limit, pts in SMALL_BONUS if wall_s <= limit), 0)


def rank(jobs: Iterable[Job], now: float | None = None,
         boosts: dict[str, int] | None = None) -> list[Job]:
    """Waiting jobs, best first: effective priority + boosts, ties to the older."""
    now = time.time() if now is None else now
    boosts = boosts or {}
    return sorted((j for j in jobs if j.state == WAITING),
                  key=lambda j: (-(effective_priority(j, now) + boosts.get(j.id, 0)), j.submitted_at))


def pick_next(jobs: Iterable[Job], now: float | None = None,
              boosts: dict[str, int] | None = None,
              active: Iterable[Job] = ()) -> Job | None:
    """Highest effective priority waiting job; ties go to the older job.

    Returns None while anything is starting/running/reclaiming.
    `boosts` adds extra points (deadline escalations). Dependencies must be
    pre-filtered by the caller.
    """
    if any(j.state in ACTIVE for j in active):
        return None
    ranked = rank(jobs, now, boosts)
    return ranked[0] if ranked else None


def transition(db: DB, job_id: str, to: str, msg: str = "", **fields) -> Job:
    """Validate the move against the table, persist fields, log an event."""
    job = db.get_job(job_id)
    if job is None:
        raise KeyError(job_id)
    if not can_transition(job.state, to):
        raise IllegalTransition(f"{job.state} -> {to} not allowed")
    db.update_job(job_id, state=to, **fields)
    db.add_event(job_id, to, msg or f"{job.state} -> {to}")
    return db.get_job(job_id)
