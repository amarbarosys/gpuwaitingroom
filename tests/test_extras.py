"""Phase 2b extras: dependencies, deadline boost, on-idle hook, preempt, CoiOS hook."""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path

from gpuwaitingroom import telemetry
from gpuwaitingroom.daemon import Daemon
from gpuwaitingroom.db import new_job_id
from gpuwaitingroom.models import FAILED, RUNNING, SUCCEEDED, WAITING, Job, JobSpec
from gpuwaitingroom.protocol import AsyncClient


def _write(path: Path, content) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(content))


def make_fake_card(root, name="card1", vram_total=25 * 1024**3, vram_used=1_000_000,
                    busy=5, temp_milli=40_000, power_micro=150_000_000):
    device = root / name / "device"
    _write(device / "mem_info_vram_total", vram_total)
    _write(device / "mem_info_vram_used", vram_used)
    _write(device / "gpu_busy_percent", busy)
    _write(device / "hwmon" / "hwmon0" / "temp1_input", temp_milli)
    _write(device / "hwmon" / "hwmon0" / "power1_average", power_micro)
    return device


def proc_state(pid: int) -> str:
    stat = Path(f"/proc/{pid}/stat").read_text()
    close = stat.rfind(")")
    return stat[close + 2:].split()[0]


def alive(pid: int) -> bool:
    try:
        return proc_state(pid) != "Z"
    except FileNotFoundError:
        return False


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


class TestPreempt:
    def test_preemptible_job_stopped_then_resumed(self, tmp_path, monkeypatch):
        monkeypatch.setattr(telemetry, "kfd_holder_pids", lambda *a, **kw: set())
        device = make_fake_card(tmp_path, vram_total=25 * 1024**3)

        async def scenario():
            d = boot(tmp_path, card_dir=str(device), sample_interval_s=0.02)
            await d.start()
            client = AsyncClient(tmp_path / "gw.sock")
            long_job = await client.request("submit", spec={
                "cmd": ["sleep", "5"], "preemptible": True,
                "estimated_vram_gb": 10.0, "client": "test"})
            job = await wait_state(client, long_job["job_id"], RUNNING)
            pid = job["pid"]
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and d._latest_sample is None:
                await asyncio.sleep(0.02)

            urgent = await client.request("submit", spec={
                "cmd": ["sleep", "0.5"], "priority": 95, "estimated_vram_gb": 10.0,
                "client": "test"})
            # the urgent job must outlive the 20 ms polling below: with instant ticks, a job of
            # ["true"] could stop and resume the long job between two looks (flaky under load)
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline and proc_state(pid) != "T":
                await asyncio.sleep(0.02)
            assert proc_state(pid) == "T"

            await wait_terminal(client, urgent["job_id"])
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline and proc_state(pid) == "T":
                await asyncio.sleep(0.02)
            assert proc_state(pid) in ("S", "R")

            await client.request("cancel", job_id=long_job["job_id"])
            await wait_terminal(client, long_job["job_id"])
            await d.stop()
        run(scenario())

    def test_cancel_while_stopped_kills_the_group(self, tmp_path, monkeypatch):
        monkeypatch.setattr(telemetry, "kfd_holder_pids", lambda *a, **kw: set())
        device = make_fake_card(tmp_path, vram_total=25 * 1024**3)

        async def scenario():
            d = boot(tmp_path, card_dir=str(device), sample_interval_s=0.02)
            await d.start()
            client = AsyncClient(tmp_path / "gw.sock")
            long_job = await client.request("submit", spec={
                "cmd": ["sleep", "30"], "preemptible": True,
                "estimated_vram_gb": 10.0, "client": "test"})
            job = await wait_state(client, long_job["job_id"], RUNNING)
            pid = job["pid"]
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and d._latest_sample is None:
                await asyncio.sleep(0.02)
            await client.request("submit", spec={
                "cmd": ["sleep", "30"], "priority": 95, "estimated_vram_gb": 10.0,
                "client": "test"})
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline and proc_state(pid) != "T":
                await asyncio.sleep(0.02)
            assert proc_state(pid) == "T"

            await client.request("cancel", job_id=long_job["job_id"])
            await wait_terminal(client, long_job["job_id"])
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline and alive(pid):
                await asyncio.sleep(0.02)
            assert not alive(pid)
            assert long_job["job_id"] not in d._preempted
            await d.stop()
        run(scenario())


class TestPredictOp:
    def test_predict_reports_queue_position_and_no_job_row(self, tmp_path):
        async def scenario():
            d = boot(tmp_path)
            await d.start()
            client = AsyncClient(tmp_path / "gw.sock")
            before = await client.request("list")
            resp = await client.request("predict", spec={
                "cmd": ["true"], "priority": 0, "estimated_vram_gb": 2.0,
                "client": "test"})
            assert resp["ok"]
            assert resp["queue_position"] == 0
            assert resp["predicted_vram_gb"] == 2.0
            after = await client.request("list")
            assert after["jobs"] == before["jobs"]
            await d.stop()
        run(scenario())


class TestCoisHook:
    def test_heartbeat_and_complete_shell_out(self, tmp_path, monkeypatch):
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        log_path = tmp_path / "cois.log"
        script = bin_dir / "cois"
        script.write_text(f'#!/bin/sh\necho "$@" >> "{log_path}"\n')
        script.chmod(0o755)
        monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")

        async def scenario():
            d = boot(tmp_path)
            await d.start()
            client = AsyncClient(tmp_path / "gw.sock")
            r = await client.request("submit", spec={
                "cmd": ["sh", "-c", "sleep 0.1"], "cois_task": "T1", "client": "test"})
            await wait_terminal(client, r["job_id"])
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and (
                    not log_path.exists() or "complete" not in log_path.read_text()):
                await asyncio.sleep(0.02)
            text = log_path.read_text()
            assert "task heartbeat T1" in text
            assert "task complete T1" in text
            await d.stop()
        run(scenario())


def test_stats_aggregates_terminal_jobs(tmp_path):
    from gpuwaitingroom.protocol import AsyncClient
    from test_daemon import boot, run, wait_terminal

    async def scenario():
        d = boot(tmp_path)
        await d.start()
        client = AsyncClient(tmp_path / "gw.sock")
        ids = []
        for cmd in (["true"], ["true"], ["false"]):
            r = await client.request("submit", spec={"cmd": cmd, "client": "test"})
            ids.append(r["job_id"])
        for jid in ids:
            await wait_terminal(client, jid)
        resp = await client.request("stats", days=1)
        assert resp["jobs"] == 3 and resp["succeeded"] == 2 and resp["failed"] == 1
        assert resp["median_queue_wait_s"] is not None
        fps = {r["cmd"]: r for r in resp["rows"]}
        assert fps["true"]["runs"] == 2 and fps["true"]["succeeded"] == 2
        assert fps["false"]["failed"] == 1 and fps["false"]["median_wall_s"] is None
        empty = await client.request("stats", days=0)
        assert empty["jobs"] == 0 and empty["rows"] == []
        await d.stop()
    run(scenario())
