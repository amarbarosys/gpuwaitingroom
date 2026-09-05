"""Scheduler + db unit tests: aging, starvation, transitions, persistence."""

from __future__ import annotations

import time

import pytest

from gpuwaitingroom.db import DB, IllegalTransition, new_job_id
from gpuwaitingroom.models import (CANCELLED, FAILED, RECLAIMING, RUNNING,
                                   STARTING, SUCCEEDED, WAITING, Job, JobSpec)
from gpuwaitingroom.scheduler import (AGE_CAP, AGE_STEP_S, can_transition,
                                      effective_priority, pick_next, transition)


@pytest.fixture
def db(tmp_path):
    d = DB(tmp_path / "jobs.db")
    yield d
    d.close()


def make_job(**kw) -> Job:
    base = dict(id=new_job_id(), kind="job", state=WAITING, priority=0,
                submitted_at=time.time(), spec=JobSpec(cmd=["true"]))
    base.update(kw)
    return Job(**base)


def submit(db: DB, job: Job) -> Job:
    db.insert_job(job)
    return job


class TestAging:
    def test_effective_priority_ages_one_per_step(self):
        job = make_job(priority=5)
        t = job.submitted_at
        assert effective_priority(job, t) == 5
        assert effective_priority(job, t + 2 * AGE_STEP_S) == 7

    def test_aging_capped(self):
        job = make_job(priority=10)
        far = job.submitted_at + 10_000 * AGE_STEP_S
        assert effective_priority(job, far) == 10 + AGE_CAP

    def test_starvation_resolution(self):
        # priority-0 job queued 61 minutes beats a fresh priority-49 job.
        old = make_job(priority=0)
        old.submitted_at = time.time() - 61 * 60
        fresh = make_job(priority=49, id=new_job_id())
        chosen = pick_next([fresh, old], now=time.time())
        assert chosen is old

    def test_ties_go_to_older_job(self):
        a = make_job(priority=10)
        b = make_job(priority=10, id=new_job_id())
        chosen = pick_next([a, b], now=time.time())
        assert chosen is a

    def test_pick_blocks_while_active(self):
        running = make_job(state=RUNNING, priority=99)
        waiting = make_job(priority=0)
        assert pick_next([waiting], active=[running], now=time.time()) is None

    def test_boosts(self):
        low = make_job(priority=0, id=new_job_id())
        high = make_job(priority=50)
        chosen = pick_next([high, low], boosts={low.id: 99}, now=time.time())
        assert chosen is low


class TestTransitions:
    def test_transition_table(self):
        assert can_transition(WAITING, STARTING)
        assert can_transition(WAITING, CANCELLED)
        assert can_transition(STARTING, RUNNING)
        assert can_transition(STARTING, FAILED)
        assert can_transition(RUNNING, RECLAIMING)
        assert can_transition(RECLAIMING, SUCCEEDED)
        assert can_transition(RECLAIMING, FAILED)
        assert can_transition(RECLAIMING, CANCELLED)
        assert not can_transition(WAITING, RUNNING)
        assert not can_transition(RUNNING, SUCCEEDED)  # reclaim always in between
        assert not can_transition(RUNNING, CANCELLED)

    def test_illegal_transition_raises_and_persists_nothing(self, db):
        job = submit(db, make_job())
        with pytest.raises(IllegalTransition):
            transition(db, job.id, RUNNING)
        assert db.get_job(job.id).state == WAITING
        assert db.events(job.id) == []

    def test_legal_transition_writes_event(self, db):
        job = submit(db, make_job())
        transition(db, job.id, STARTING)
        job = transition(db, job.id, RUNNING)
        assert job.state == RUNNING
        ev = db.events(job.id)
        assert [e.state for e in ev] == [STARTING, RUNNING]
        assert ev[0].msg == f"waiting -> {STARTING}"


class TestDb:
    def test_roundtrip_preserves_spec_and_columns(self, db):
        spec = JobSpec(cmd=["python", "-c", "x"], priority=3,
                       env={"A": "b"}, estimated_vram_gb=12.5, timeout_s=9)
        job = make_job(priority=3, spec=spec)
        submit(db, job)
        got = db.get_job(job.id)
        assert got.spec == spec
        assert got.id == job.id
        assert got.state == WAITING
        assert got.priority == 3

    def test_update_and_events_ordering(self, db):
        job = submit(db, make_job())
        db.update_job(job.id, state=RUNNING, pid=42)
        db.add_event(job.id, "running", "spawned pid 42")
        db.add_event(job.id, "reclaiming", "exited 0")
        job = db.get_job(job.id)
        assert job.state == RUNNING and job.pid == 42
        ev = db.events(job.id)
        assert [e.state for e in ev] == ["running", "reclaiming"]
        # latest-first view
        tail = db.events(job.id, limit=1)
        assert tail[0].state == "reclaiming"

    def test_list_filters_by_state(self, db):
        a = submit(db, make_job())
        b = make_job(id=new_job_id(), state=RUNNING)
        submit(db, b)
        waiting = db.list_jobs(state=WAITING)
        assert [j.id for j in waiting] == [a.id]

    def test_job_ids_unique_and_short(self, db):
        ids = {new_job_id() for _ in range(200)}
        assert len(ids) == 200
        assert all(len(i) <= 16 and i.isalnum() for i in ids)

    def test_wal_mode(self, db):
        pragma = db.conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert pragma == "wal"

    def test_spec_validation(self):
        assert JobSpec().validate() == "cmd required for kind=job"
        assert JobSpec(cmd=["a"], priority=-1).validate() == \
            "priority out of range 0..100"
        assert JobSpec(cmd=["a"], timeout_s=0).validate() == \
            "timeout_s must be positive"
        assert JobSpec(kind="lease").validate() == \
            "lease_holder required for kind=lease"
        lease = JobSpec(kind="lease", lease_holder="h",
                        target_service="http://127.0.0.1:8188")
        assert lease.validate() is None
        assert JobSpec(cmd=["a"], kind="bogus").validate() == \
            "unknown kind: bogus"
