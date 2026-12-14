"""Daemon integration tests: live daemon on a temp socket + temp db."""

from __future__ import annotations

import asyncio
import json
import os
import time

import threading
import pytest

from gpuwaitingroom import runner
from gpuwaitingroom.daemon import Daemon, DaemonError
from gpuwaitingroom.models import CANCELLED, FAILED, RUNNING, SUCCEEDED, WAITING
from gpuwaitingroom.protocol import AsyncClient, RPCError


def boot(paths, **kw) -> Daemon:
    kw.setdefault("tick_s", 0.05)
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
        await asyncio.sleep(0.03)
    raise AssertionError(f"job {job_id} never reached {state}; last={last!r}")


async def wait_terminal(client, job_id, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        last = (await client.request("status", job_id=job_id))["job"]
        if last["state"] in ("succeeded", "failed", "cancelled"):
            return last
        await asyncio.sleep(0.03)
    raise AssertionError(f"job {job_id} never went terminal; last={last!r}")


async def detach_daemon(d: Daemon):
    """Simulate daemon death inside the running test loop.

    In-process children would otherwise linger as zombies (the test process
    stays alive as their parent), so a reaper thread per Popen stands in for
    init adopting the orphans after a real daemon exit.
    """
    if d._server is not None:
        d._server.close()
        await d._server.wait_closed()
        d._server = None
    if d._tick_task is not None:
        d._tick_task.cancel()
        try:
            await d._tick_task
        except asyncio.CancelledError:
            pass
        d._tick_task = None
    if d.db is not None:
        d.db.close()
        d.db = None
    if d._lock_fd is not None:
        os.close(d._lock_fd)
        d._lock_fd = None
    try:
        d.socket_path.unlink()
    except OSError:
        pass
    for proc in list(d._procs.values()):
        threading.Thread(target=proc.wait, daemon=True).start()


class TestLifecycle:
    def test_priority_order_respected(self, tmp_path):
        async def scenario():
            d = boot(tmp_path)
            await d.start()
            client = AsyncClient(tmp_path / "gw.sock")
            marker = tmp_path / "order.txt"
            jobs = {}
            # B first (would start instantly), then A (p0), then C (p10)
            for mark, prio in (("B", 20), ("A", 0), ("C", 10)):
                r = await client.request("submit", spec={
                    "cmd": ["sh", "-c", f"sleep 0.2; echo {mark} >> {marker}"],
                    "priority": prio, "client": "test"})
                jobs[mark] = r["job_id"]
            for jid in jobs.values():
                await wait_terminal(client, jid)
            assert marker.read_text().split() == ["B", "C", "A"]
            await d.stop()
        run(scenario())

    def test_cancel_running_leaves_no_process(self, tmp_path):
        async def scenario():
            d = boot(tmp_path)
            await d.start()
            client = AsyncClient(tmp_path / "gw.sock")
            r = await client.request("submit", spec={"cmd": ["sleep", "300"],
                                                     "client": "test"})
            jid = r["job_id"]
            job = await wait_state(client, jid, RUNNING)
            pgid = job["pgid"]
            resp = await client.request("cancel", job_id=jid)
            assert resp["state"] == "cancelling"
            ended = await wait_terminal(client, jid)
            assert ended["state"] == CANCELLED
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and runner.pgid_alive(pgid):
                await asyncio.sleep(0.05)
            assert not runner.pgid_alive(pgid)
            assert runner.pids_in_group(pgid) == []
            await d.stop()
        run(scenario())

    def test_cancel_waiting_is_immediate(self, tmp_path):
        async def scenario():
            d = boot(tmp_path)
            await d.start()
            client = AsyncClient(tmp_path / "gw.sock")
            blocker = await client.request("submit", spec={"cmd": ["sleep", "300"]})
            victim = await client.request("submit", spec={"cmd": ["true"]})
            await wait_state(client, blocker["job_id"], RUNNING)
            resp = await client.request("cancel", job_id=victim["job_id"])
            assert resp["state"] == CANCELLED
            got = (await client.request("status", job_id=victim["job_id"]))["job"]
            assert got["state"] == CANCELLED
            # wait / follow on a job cancelled while queued must return, not hang
            waited = await asyncio.wait_for(
                client.request("wait", job_id=victim["job_id"]), 3)
            assert waited["state"] == CANCELLED
            msgs = await asyncio.wait_for(
                client.stream("logs", job_id=victim["job_id"], follow=True), 3)
            assert msgs[-1].get("done")
            await d.stop()
        run(scenario())

    def test_timeout_kills_grandchild_tree(self, tmp_path):
        async def scenario():
            d = boot(tmp_path)
            await d.start()
            client = AsyncClient(tmp_path / "gw.sock")
            r = await client.request("submit", spec={
                "cmd": ["sh", "-c", "sleep 300 & wait"], "timeout_s": 0.6,
                "client": "test"})
            jid = r["job_id"]
            job = await wait_state(client, jid, RUNNING)
            pgid = job["pgid"]
            deadline = time.monotonic() + 5  # admission is immediate now: sh may not have forked yet
            while time.monotonic() < deadline and len(runner.pids_in_group(pgid)) < 2:
                await asyncio.sleep(0.02)
            assert len(runner.pids_in_group(pgid)) >= 2  # bash + sleep
            ended = await wait_terminal(client, jid, timeout=15)
            assert ended["state"] == FAILED
            assert ended["error"] == "timeout"
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and runner.pgid_alive(pgid):
                await asyncio.sleep(0.05)
            assert not runner.pgid_alive(pgid)
            assert runner.pids_in_group(pgid) == []
            await d.stop()
        run(scenario())

    def test_exit_code_and_result_json(self, tmp_path):
        async def scenario():
            d = boot(tmp_path)
            await d.start()
            client = AsyncClient(tmp_path / "gw.sock")
            ok = await client.request("submit", spec={"cmd": ["sh", "-c", "exit 3"]})
            wait = await client.request("wait", job_id=ok["job_id"], timeout=10)
            assert wait["state"] == FAILED
            assert wait["exit_code"] == 3
            result = json.loads(open(wait["result_json"]).read())
            assert result["state"] == FAILED and result["exit_code"] == 3
            assert result["wall_s"] is not None
            await d.stop()
        run(scenario())

    def test_follow_streams_output_written_before_attach(self, tmp_path):
        # `gpu-wait run` submits, then attaches: a fast job's first lines are
        # already on disk. follow must replay them, or every parameter a job
        # prints at start-up is lost to the caller reading it back.
        async def scenario():
            d = boot(tmp_path)
            await d.start()
            client = AsyncClient(tmp_path / "gw.sock")
            r = await client.request("submit", spec={
                "cmd": ["sh", "-c", "echo first-line; echo second-line"]})
            jid = r["job_id"]
            await client.request("wait", job_id=jid, timeout=10)
            msgs = await client.stream("logs", job_id=jid, follow=True)
            text = "".join(m.get("text", "") for m in msgs)
            assert "first-line" in text and "second-line" in text
            tailed = await client.stream("logs", job_id=jid, follow=True, since_end=True)
            assert "first-line" not in "".join(m.get("text", "") for m in tailed)
            await d.stop()
        run(scenario())

    def test_logs_tail_and_wait_result(self, tmp_path):
        async def scenario():
            d = boot(tmp_path)
            await d.start()
            client = AsyncClient(tmp_path / "gw.sock")
            r = await client.request("submit", spec={
                "cmd": ["sh", "-c", "echo hello-out; echo boom-err >&2"]})
            jid = r["job_id"]
            wait = await client.request("wait", job_id=jid, timeout=10)
            assert wait["state"] == SUCCEEDED
            msgs = await client.stream("logs", job_id=jid)
            text = "".join(m.get("text", "") for m in msgs)
            assert "hello-out" in text and "boom-err" in text
            assert msgs[-1].get("done") is True
            await d.stop()
        run(scenario())


    def test_stop_without_server_close_clients(self, tmp_path):
        """stop() must work where asyncio.Server has no close_clients (pre-3.14)."""
        async def scenario():
            d = boot(tmp_path)
            await d.start()
            inner = d._server

            class LegacyServer:
                def __init__(self, server):
                    self._server = server
                    self.closed = False

                def close(self):
                    self.closed = True
                    self._server.close()

                async def wait_closed(self):
                    await self._server.wait_closed()

            legacy = LegacyServer(inner)
            d._server = legacy
            await d.stop()
            assert legacy.closed
            assert d._server is None

        run(scenario())


class TestRecovery:
    def test_reattach_after_daemon_restart(self, tmp_path):
        async def scenario():
            marker = tmp_path / "done.txt"
            d1 = boot(tmp_path)
            await d1.start()
            client = AsyncClient(tmp_path / "gw.sock")
            r = await client.request("submit", spec={
                "cmd": ["sh", "-c", f"sleep 1.5; echo done >> {marker}"]})
            jid = r["job_id"]
            job = await wait_state(client, jid, RUNNING)
            pid = job["pid"]
            await detach_daemon(d1)  # job keeps running; init-like reaper thread
            d2 = boot(tmp_path)
            await d2.start()
            try:
                client2 = AsyncClient(tmp_path / "gw.sock")
                job2 = await wait_state(client2, jid, RUNNING)
                assert job2["pid"] == pid  # re-attached, never killed
                events = (await client2.request("status", job_id=jid))["events"]
                assert any("re-attached" in e["msg"] for e in events)
                ended = await wait_terminal(client2, jid)
                assert ended["state"] == SUCCEEDED
                assert marker.read_text().strip() == "done"
                assert ended["error"] is None
            finally:
                await d2.stop()
        run(scenario())

    def test_dead_job_failed_on_restart(self, tmp_path):
        async def scenario():
            d1 = boot(tmp_path)
            await d1.start()
            client = AsyncClient(tmp_path / "gw.sock")
            r = await client.request("submit", spec={"cmd": ["sleep", "0.3"]})
            jid = r["job_id"]
            await wait_state(client, jid, RUNNING)
            await detach_daemon(d1)  # crash while the job runs
            await asyncio.sleep(0.5)  # job dies while the daemon is down
            d2 = boot(tmp_path)
            await d2.start()
            try:
                client2 = AsyncClient(tmp_path / "gw.sock")
                ended = await wait_terminal(client2, jid)
                assert ended["state"] == FAILED
                assert ended["error"] == "daemon restart"
            finally:
                await d2.stop()
        run(scenario())

    def test_daemon_singleton_lock(self, tmp_path):
        async def scenario():
            d1 = boot(tmp_path)
            await d1.start()
            d2 = boot(tmp_path)
            with pytest.raises(DaemonError):
                await d2.start()
            await d1.stop()
        run(scenario())


class TestValidation:
    def test_unknown_job_and_bad_spec(self, tmp_path):
        async def scenario():
            d = boot(tmp_path)
            await d.start()
            client = AsyncClient(tmp_path / "gw.sock")
            with pytest.raises(RPCError):
                await client.request("status", job_id="nope123")
            with pytest.raises(RPCError) as ei:
                await client.request("submit", spec={"cmd": [], "priority": 99})
            assert "cmd required" in str(ei.value)
            with pytest.raises(RPCError):
                await client.request("bogus-op")
            v = await client.request("version")
            assert v["ok"] and isinstance(v["version"], str)
            await d.stop()
        run(scenario())
