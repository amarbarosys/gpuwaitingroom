"""Phase 2b extras: dependencies, deadline boost, on-idle hook, preempt, CoiOS hook."""

from __future__ import annotations

import asyncio
import time

from gpuwaitingroom.daemon import Daemon
from gpuwaitingroom.db import new_job_id
from gpuwaitingroom.models import FAILED, RUNNING, SUCCEEDED, WAITING, Job, JobSpec
from gpuwaitingroom.protocol import AsyncClient


def boot(paths, **kw) -> Daemon:
    kw.setdefault("tick_s", 0.02)
    return Daemon(db_path=paths / "jobs.db", socket_path=paths / "gw.sock",
                  runs_dir=paths / "runs", **kw)


def run(coro):
    return asyncio.run(coro)


async def wait_state(client, job_id, state, timeout=10.0):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = (await client.request("status", job_id=job_id))["job"]
        if last["state"] == state:
            return last
        await asyncio.sleep(0.02)
    raise AssertionError(f"job {job_id} never reached {state}; last={last!r}")


async def wait_terminal(client, job_id, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        last = (await client.request("status", job_id=job_id))["job"]
        if last["state"] in ("succeeded", "failed", "cancelled"):
            return last
        await asyncio.sleep(0.02)
    raise AssertionError(f"job {job_id} never went terminal; last={last!r}")


class TestDependencies:
    def test_child_waits_for_parent_then_runs(self, tmp_path):
        async def scenario():
            d = boot(tmp_path)
            await d.start()
            client = AsyncClient(tmp_path / "gw.sock")
            marker = tmp_path / "order.txt"
            parent = await client.request("submit", spec={
                "cmd": ["sh", "-c", f"sleep 0.3; echo parent >> {marker}"],
                "client": "test"})
            child = await client.request("submit", spec={
                "cmd": ["sh", "-c", f"echo child >> {marker}"],
                "after": parent["job_id"], "client": "test"})
            waiting = await client.request("status", job_id=child["job_id"])
            assert waiting["job"]["state"] == WAITING
            ended = await wait_terminal(client, child["job_id"])
            assert ended["state"] == SUCCEEDED
            assert marker.read_text().split() == ["parent", "child"]
            await d.stop()
        run(scenario())

    def test_after_success_fails_child_when_parent_fails(self, tmp_path):
        async def scenario():
            d = boot(tmp_path)
            await d.start()
            client = AsyncClient(tmp_path / "gw.sock")
            parent = await client.request("submit", spec={
                "cmd": ["sh", "-c", "exit 1"], "client": "test"})
            await wait_terminal(client, parent["job_id"])
            child = await client.request("submit", spec={
                "cmd": ["true"], "after": parent["job_id"], "after_success": True,
                "client": "test"})
            ended = await wait_terminal(client, child["job_id"])
            assert ended["state"] == FAILED
            assert ended["error"] == "dependency failed"
            await d.stop()
        run(scenario())


class TestDeadlineBoost:
    def test_past_deadline_escalates_over_higher_base_priority(self, tmp_path):
        async def scenario():
            d = boot(tmp_path)
            await d.start()
            client = AsyncClient(tmp_path / "gw.sock")
            blocker = await client.request("submit", spec={
                "cmd": ["sleep", "0.3"], "client": "test"})
            await wait_state(client, blocker["job_id"], RUNNING)

            urgent = Job(id=new_job_id(), kind="job", state=WAITING, priority=0,
                        submitted_at=time.time(),
                        spec=JobSpec(cmd=["true"], priority=0,
                                     deadline=time.time() - 10))
            d.db.insert_job(urgent)
            await client.request("submit", spec={
                "cmd": ["true"], "priority": 50, "client": "test"})

            status = {}
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                status = (await client.request("status", job_id=urgent.id))["job"]
                if status["effective_priority"] >= 10_000:
                    break
                await asyncio.sleep(0.02)
            assert status["effective_priority"] >= 10_000
            events = (await client.request("status", job_id=urgent.id))["events"]
            assert len([e for e in events if "deadline escalation" in e["msg"]]) == 1

            ended = await wait_terminal(client, urgent.id)
            assert ended["state"] == SUCCEEDED
            await wait_terminal(client, blocker["job_id"])
            await d.stop()
        run(scenario())


class TestOnIdleHook:
    def test_fires_on_empty_queue_and_on_refill(self, tmp_path):
        marker = tmp_path / "idle-hits.txt"

        async def scenario():
            d = boot(tmp_path, on_idle=f"printf fired >> {marker}")
            await d.start()
            client = AsyncClient(tmp_path / "gw.sock")
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and not marker.exists():
                await asyncio.sleep(0.02)
            assert marker.exists()
            first_len = len(marker.read_text())
            assert first_len > 0

            r = await client.request("submit", spec={"cmd": ["true"], "client": "test"})
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and len(marker.read_text()) <= first_len:
                await asyncio.sleep(0.02)
            assert len(marker.read_text()) > first_len
            await wait_terminal(client, r["job_id"])
            await d.stop()
        run(scenario())
