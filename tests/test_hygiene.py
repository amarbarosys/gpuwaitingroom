"""Telemetry wiring: gpu op, baseline, real reclaim check, admission guards.

Fake sysfs tree driven by rewriting files between assertions -- no real GPU
required. kfd_holder_pids is monkeypatched wherever a test cares about exact
reclaim readiness, since the real /proc has no controllable holder set.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

from gpuwaitingroom import config, telemetry
from gpuwaitingroom.daemon import Daemon
from gpuwaitingroom.db import new_job_id
from gpuwaitingroom.models import (RECLAIMING, RUNNING, SUCCEEDED, WAITING, Job,
                                   JobSpec)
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


def boot(paths, **kw) -> Daemon:
    kw.setdefault("tick_s", 0.02)
    kw.setdefault("sample_interval_s", 0.02)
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
            result = await client.request("wait", job_id=job_id, timeout=1)
            return result
        await asyncio.sleep(0.02)
    raise AssertionError(f"job {job_id} never went terminal")


async def wait_baseline(d: Daemon, timeout=5.0):
    deadline = time.monotonic() + timeout
    while d._baseline_bytes is None and time.monotonic() < deadline:
        await asyncio.sleep(0.02)
    assert d._baseline_bytes is not None, "baseline never established"


class TestGpuOp:
    def test_reports_used_total_temp_baseline_after_ticks(self, tmp_path, monkeypatch):
        monkeypatch.setattr(telemetry, "kfd_holder_pids", lambda *a, **kw: set())
        device = make_fake_card(tmp_path, vram_used=2_000_000, temp_milli=41_000)

        async def scenario():
            d = boot(tmp_path, card_dir=str(device))
            await d.start()
            client = AsyncClient(tmp_path / "gw.sock")
            await wait_baseline(d)
            gpu = await client.request("gpu")
            assert gpu["ok"]
            assert gpu["vram_used"] == 2_000_000
            assert gpu["vram_total"] == 25 * 1024**3
            assert gpu["temp_c"] == 41.0
            assert gpu["baseline_bytes"] == 2_000_000
            assert len(gpu["ring"]) >= 10
            assert gpu["thermal_hold"] is False
            assert gpu["reclaim"]["active"] is False
            await d.stop()

        run(scenario())


class TestReclaimAndPeak:
    def test_waits_for_vram_drop_then_finalizes_with_peak(self, tmp_path, monkeypatch):
        monkeypatch.setattr(telemetry, "kfd_holder_pids", lambda *a, **kw: set())
        device = make_fake_card(tmp_path, vram_used=2_000_000)

        async def scenario():
            d = boot(tmp_path, card_dir=str(device), reclaim_timeout_s=5.0)
            await d.start()
            client = AsyncClient(tmp_path / "gw.sock")
            await wait_baseline(d)
            assert d._baseline_bytes == 2_000_000
            elevated = d._baseline_bytes + 3 * 1024**3

            r = await client.request("submit", spec={
                "cmd": ["sh", "-c", "sleep 0.3"], "client": "test"})
            jid = r["job_id"]
            await wait_state(client, jid, RUNNING)
            _write(device / "mem_info_vram_used", elevated)
            await asyncio.sleep(0.1)  # let the sampler observe the elevated usage
            await wait_state(client, jid, RECLAIMING)
            await asyncio.sleep(0.15)
            still = await client.request("status", job_id=jid)
            assert still["job"]["state"] == RECLAIMING

            _write(device / "mem_info_vram_used", d._baseline_bytes)
            ended = await wait_terminal(client, jid)
            assert ended["state"] == SUCCEEDED
            assert ended["peak_vram_gb"] == 3.0
            result = json.loads(Path(ended["result_json"]).read_text())
            assert result["peak_vram_gb"] == 3.0
            await d.stop()

        run(scenario())

    def test_timeout_warns_with_leftover_info_and_proceeds(self, tmp_path, monkeypatch):
        holders = {"value": set()}
        monkeypatch.setattr(telemetry, "kfd_holder_pids", lambda *a, **kw: holders["value"])
        device = make_fake_card(tmp_path, vram_used=2_000_000)

        async def scenario():
            d = boot(tmp_path, card_dir=str(device), reclaim_timeout_s=0.15)
            await d.start()
            client = AsyncClient(tmp_path / "gw.sock")
            await wait_baseline(d)
            holders["value"] = {4242}  # leftover kfd holder appears after baseline capture

            r = await client.request("submit", spec={
                "cmd": ["sh", "-c", "sleep 0.05"], "client": "test"})
            jid = r["job_id"]
            ended = await wait_terminal(client, jid)
            assert ended["state"] == SUCCEEDED
            events = (await client.request("status", job_id=jid))["events"]
            msg = next(e["msg"] for e in events if "reclaim timeout" in e["msg"])
            assert "4242" in msg
            assert "vram_delta" in msg
            await d.stop()

        run(scenario())

    def test_gpu_use_outside_the_queue_does_not_hold_reclaim(self, tmp_path, monkeypatch):
        """A program that opens the GPU outside the queue while a job runs (pid 1 stands in:
        another cgroup, no job tag) and its VRAM are not the job's leftovers."""
        holders = {"value": set()}
        monkeypatch.setattr(telemetry, "kfd_holder_pids", lambda *a, **kw: holders["value"])
        device = make_fake_card(tmp_path, vram_used=2_000_000)

        async def scenario():
            d = boot(tmp_path, card_dir=str(device), reclaim_timeout_s=30.0)
            outside = {"vram": 0}
            d._outside_vram = lambda: outside["vram"]
            await d.start()
            client = AsyncClient(tmp_path / "gw.sock")
            await wait_baseline(d)
            holders["value"] = {1}
            outside["vram"] = 3 * 1024**3
            _write(device / "mem_info_vram_used", d._baseline_bytes + 3 * 1024**3)

            r = await client.request("submit", spec={"cmd": ["sh", "-c", "sleep 0.05"], "client": "test"})
            ended = await asyncio.wait_for(wait_terminal(client, r["job_id"]), 5)
            assert ended["state"] == SUCCEEDED
            events = (await client.request("status", job_id=r["job_id"]))["events"]
            assert any("outside the queue ignored: pids [1], 3.00 GB" in e["msg"] for e in events)
            assert not any("reclaim timeout" in e["msg"] for e in events)
            await d.stop()

        run(scenario())

    def test_strict_reclaim_holds_instead_of_proceeding(self, tmp_path, monkeypatch):
        holders = {"value": set()}
        monkeypatch.setattr(telemetry, "kfd_holder_pids", lambda *a, **kw: holders["value"])
        device = make_fake_card(tmp_path, vram_used=2_000_000)

        async def scenario():
            d = boot(tmp_path, card_dir=str(device), reclaim_timeout_s=0.1,
                     strict_reclaim=True)
            await d.start()
            client = AsyncClient(tmp_path / "gw.sock")
            await wait_baseline(d)
            holders["value"] = {9999}

            r = await client.request("submit", spec={
                "cmd": ["sh", "-c", "sleep 0.05"], "client": "test"})
            jid = r["job_id"]
            await wait_state(client, jid, RECLAIMING)
            await asyncio.sleep(0.5)  # well past reclaim_timeout_s
            status = await client.request("status", job_id=jid)
            assert status["job"]["state"] == RECLAIMING
            hold_events = [e for e in status["events"] if "strict-reclaim" in e["msg"]]
            assert len(hold_events) == 1
            assert "9999" in hold_events[0]["msg"]
            await d.stop()

        run(scenario())


class TestThermalHold:
    def test_blocks_admission_then_resumes_with_one_event(self, tmp_path, monkeypatch):
        monkeypatch.setattr(telemetry, "kfd_holder_pids", lambda *a, **kw: set())
        device = make_fake_card(tmp_path, temp_milli=60_000)

        async def scenario():
            d = boot(tmp_path, card_dir=str(device), thermal_max_c=50.0)
            await d.start()
            client = AsyncClient(tmp_path / "gw.sock")
            r = await client.request("submit", spec={
                "cmd": ["sh", "-c", "sleep 0.05"], "client": "test"})
            jid = r["job_id"]
            await asyncio.sleep(0.2)  # several ticks while hot; must hold, not spam
            status = await client.request("status", job_id=jid)
            assert status["job"]["state"] == WAITING
            hold_events = [e for e in status["events"] if "thermal hold" in e["msg"]]
            assert len(hold_events) == 1

            _write(device / "hwmon" / "hwmon0" / "temp1_input", 30_000)
            ended = await wait_terminal(client, jid)
            assert ended["state"] == SUCCEEDED
            await d.stop()

        run(scenario())


class TestAdmissionEstimates:
    def test_deficit_event_recorded_and_admission_proceeds(self, tmp_path, monkeypatch):
        monkeypatch.setattr(telemetry, "kfd_holder_pids", lambda *a, **kw: set())
        device = make_fake_card(tmp_path, vram_total=4 * 1024**3, vram_used=2 * 1024**3)

        async def scenario():
            d = boot(tmp_path, card_dir=str(device))
            await d.start()
            client = AsyncClient(tmp_path / "gw.sock")
            await asyncio.sleep(0.05)  # ensure at least one sample landed
            r = await client.request("submit", spec={
                "cmd": ["sh", "-c", "sleep 0.05"], "estimated_vram_gb": 3.0,
                "client": "test"})
            jid = r["job_id"]
            ended = await wait_terminal(client, jid)
            assert ended["state"] == SUCCEEDED
            events = (await client.request("status", job_id=jid))["events"]
            assert any(e["msg"] == "admitted_with_deficit" for e in events)
            await d.stop()

        run(scenario())

    def test_estimate_filled_from_matching_fingerprint_history(self, tmp_path, monkeypatch):
        monkeypatch.setattr(telemetry, "kfd_holder_pids", lambda *a, **kw: set())
        device = make_fake_card(tmp_path)
        cmd = ["sh", "-c", "sleep 0.05"]
        fp = telemetry.fingerprint_of(cmd)

        async def scenario():
            d = boot(tmp_path, card_dir=str(device))
            await d.start()
            for peak, wall in [(2.0, 1.0), (5.0, 2.0)]:
                j = Job(id=new_job_id(), kind="job", state=SUCCEEDED, priority=0,
                        submitted_at=time.time(), spec=JobSpec(cmd=cmd),
                        ended_at=time.time())
                d.db.insert_job(j)
                d.db.update_job(j.id, state=SUCCEEDED, fingerprint=fp,
                                peak_vram_gb=peak, wall_s=wall, ended_at=j.ended_at)

            client = AsyncClient(tmp_path / "gw.sock")
            r = await client.request("submit", spec={"cmd": cmd, "client": "test"})
            jid = r["job_id"]
            ended = await wait_terminal(client, jid)
            assert ended["state"] == SUCCEEDED
            events = (await client.request("status", job_id=jid))["events"]
            msg = next(e["msg"] for e in events if "estimated" in e["msg"])
            assert "5.500" in msg  # max(2.0, 5.0) * 1.1 slack
            assert "(2 runs)" in msg
            await d.stop()

        run(scenario())


class TestDisabledTelemetry:
    def test_bogus_card_dir_behaves_like_disabled(self, tmp_path):
        async def scenario():
            d = boot(tmp_path, card_dir=str(tmp_path / "no-such-card"))
            await d.start()
            client = AsyncClient(tmp_path / "gw.sock")
            r = await client.request("submit", spec={
                "cmd": ["sh", "-c", "exit 0"], "client": "test"})
            jid = r["job_id"]
            ended = await wait_terminal(client, jid)
            assert ended["state"] == SUCCEEDED
            assert ended["peak_vram_gb"] is None
            gpu = await client.request("gpu")
            assert gpu["vram_used"] is None
            assert gpu["baseline_bytes"] is None
            assert gpu["thermal_hold"] is False
            await d.stop()

        run(scenario())


def test_unit_keeps_jobs_across_restart():
    """Without KillMode=process systemd kills the whole cgroup on restart: every job dies
    before the new daemon can re-attach it."""
    from pathlib import Path
    unit = (Path(__file__).parent.parent / "systemd" / "gpu-waitd.service").read_text()
    assert "\nKillMode=process\n" in unit
