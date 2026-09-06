"""Shared admission: one rule covers residents, leases-as-processes, concurrency."""
from __future__ import annotations

import asyncio
import time

from gpuwaitingroom import telemetry
from gpuwaitingroom.models import RUNNING, WAITING
from gpuwaitingroom.protocol import AsyncClient
from test_extras import boot, make_fake_card, run, wait_state, wait_terminal


async def _states(client, ids):
    return [(await client.request("status", job_id=i))["job"]["state"] for i in ids]


async def _settle(client, ids, expect, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if await _states(client, ids) == expect:
            return True
        await asyncio.sleep(0.02)
    return await _states(client, ids) == expect


def _boot(tmp_path, monkeypatch):
    monkeypatch.setattr(telemetry, "kfd_holder_pids", lambda *a, **kw: set())
    device = make_fake_card(tmp_path, vram_total=25 * 1024**3)
    return boot(tmp_path, card_dir=str(device), sample_interval_s=0.02)


async def _submit(client, vram, shared=True, cmd=("sleep", "5")):
    r = await client.request("submit", spec={"cmd": list(cmd), "shared": shared,
                                              "estimated_vram_gb": vram, "client": "test"})
    return r["job_id"]


def test_shared_jobs_corun_until_budget(tmp_path, monkeypatch):
    async def scenario():
        d = _boot(tmp_path, monkeypatch)
        await d.start()
        client = AsyncClient(tmp_path / "gw.sock")
        while d._latest_sample is None:
            await asyncio.sleep(0.02)
        a = await _submit(client, 4.0)
        b = await _submit(client, 4.0)
        big = await _submit(client, 20.0)
        assert await _settle(client, [a, b, big], [RUNNING, RUNNING, WAITING])
        await client.request("cancel", job_id=a)
        await client.request("cancel", job_id=b)
        await wait_terminal(client, a)
        await wait_terminal(client, b)
        await wait_state(client, big, RUNNING)
        await d.stop()
    run(scenario())


def test_exclusive_joins_residents_but_is_never_joined(tmp_path, monkeypatch):
    async def scenario():
        d = _boot(tmp_path, monkeypatch)
        await d.start()
        client = AsyncClient(tmp_path / "gw.sock")
        while d._latest_sample is None:
            await asyncio.sleep(0.02)
        resident = await _submit(client, 2.0)
        excl = await _submit(client, 2.0, shared=False)
        # an exclusive job may join residents; nothing may join it afterwards
        assert await _settle(client, [resident, excl], [RUNNING, RUNNING])
        late_shared = await _submit(client, 2.0)
        assert await _settle(client, [resident, excl, late_shared], [RUNNING, RUNNING, WAITING])
        await client.request("cancel", job_id=excl)
        await wait_terminal(client, excl)
        await wait_state(client, late_shared, RUNNING)
        await d.stop()
    run(scenario())


def test_run_wrapper_survives_daemon_restart(tmp_path, monkeypatch):
    """A resident launched via `gpu-wait run` must not exit when gpu-waitd restarts."""
    from gpuwaitingroom.cli import wait_resilient

    async def scenario():
        d1 = _boot(tmp_path, monkeypatch)
        await d1.start()
        client = AsyncClient(tmp_path / "gw.sock")
        job = await _submit(client, 1.0, cmd=("sleep", "2"))
        await wait_state(client, job, RUNNING)
        waiter = asyncio.create_task(asyncio.to_thread(
            wait_resilient, tmp_path / "gw.sock", job, 0.05))
        await asyncio.sleep(0.2)
        await asyncio.wait_for(d1.stop(), 3)   # must not block on the open wait stream
        await asyncio.sleep(0.3)
        d2 = _boot(tmp_path, monkeypatch)
        await d2.start()
        result = await asyncio.wait_for(waiter, 10)
        assert result["state"] == "succeeded"
        await d2.stop()
    run(scenario())
