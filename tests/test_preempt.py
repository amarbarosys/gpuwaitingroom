"""Robust scheduling: `set`, kill-and-requeue preemption, low-use downgrade, list flags."""
from __future__ import annotations

import asyncio
import time

import pytest

from gpuwaitingroom import cli, config, telemetry
from gpuwaitingroom.db import DB
from gpuwaitingroom.models import JobSpec, RUNNING, WAITING
from gpuwaitingroom.protocol import AsyncClient, RPCError
from test_extras import boot, make_fake_card, run, wait_state, wait_terminal


def _boot(tmp_path, monkeypatch, busy=5, **kw):
    kw.setdefault("preempt_min_run_s", 0.0)
    monkeypatch.setattr(telemetry, "kfd_holder_pids", lambda *a, **k: set())
    device = make_fake_card(tmp_path, vram_total=25 * 1024**3, busy=busy)
    return boot(tmp_path, card_dir=str(device), sample_interval_s=0.02, **kw)


async def _up(tmp_path, monkeypatch, **kw):
    d = _boot(tmp_path, monkeypatch, **kw)
    await d.start()
    while d._latest_sample is None:
        await asyncio.sleep(0.02)
    return d, AsyncClient(tmp_path / "gw.sock")


async def _submit(client, **spec):
    spec.setdefault("cmd", ["sleep", "30"])
    spec.setdefault("client", "test")
    return (await client.request("submit", spec=spec))["job_id"]


async def _status(client, job_id):
    return await client.request("status", job_id=job_id)


async def _stays(client, job_id, state, secs):
    end = time.monotonic() + secs
    while time.monotonic() < end:
        assert (await _status(client, job_id))["job"]["state"] == state
        await asyncio.sleep(0.05)


# ---- 1. set -----------------------------------------------------------------

def test_set_changes_waiting_job_and_persists(tmp_path, monkeypatch):
    async def scenario():
        d, c = await _up(tmp_path, monkeypatch)
        a = await _submit(c)
        await wait_state(c, a, RUNNING)
        w = await _submit(c, priority=5)
        r = await c.request("set", job_id=w, shared=True, preemptible=True, priority=30, vram=3.0)
        assert r["job"]["priority"] == 30 and r["job"]["shared"] and r["job"]["preemptible"]
        st = await _status(c, w)
        assert st["job"]["estimated_vram_gb"] == 3.0
        assert "set by" in st["events"][-1]["msg"] and "priority 5 -> 30" in st["events"][-1]["msg"]
        stored = DB(tmp_path / "jobs.db").get_job(w)  # a second connection sees the persisted row
        assert stored.priority == 30 and stored.spec.shared and stored.spec.preemptible
        assert stored.spec.estimated_vram_gb == 3.0
        r = await c.request("set", job_id=w, shared=False)
        assert r["job"]["shared"] is False
        await d.stop()
    run(scenario())


def test_set_is_honoured_by_the_next_admission(tmp_path, monkeypatch):
    async def scenario():
        d, c = await _up(tmp_path, monkeypatch)
        a = await _submit(c, shared=True, estimated_vram_gb=2.0, timeout_s=100)  # transient shared job
        await wait_state(c, a, RUNNING)
        w = await _submit(c, estimated_vram_gb=2.0)  # exclusive: cannot join a transient job
        await _stays(c, w, WAITING, 0.4)
        await c.request("set", job_id=w, shared=True)
        await wait_state(c, w, RUNNING, timeout=5)
        await d.stop()
    run(scenario())


def test_set_rules(tmp_path, monkeypatch):
    async def scenario():
        d, c = await _up(tmp_path, monkeypatch)
        a = await _submit(c)
        await wait_state(c, a, RUNNING)
        w = await _submit(c)
        with pytest.raises(RPCError, match="nothing to set"):
            await c.request("set", job_id=w)
        with pytest.raises(RPCError, match="priority"):
            await c.request("set", job_id=w, priority=101)
        with pytest.raises(RPCError, match="vram"):
            await c.request("set", job_id=w, vram=0)
        with pytest.raises(RPCError, match="unknown job"):
            await c.request("set", job_id="nope", shared=True)
        # a running job takes --preemptible / --shared only
        assert (await c.request("set", job_id=a, preemptible=True))["job"]["preemptible"]
        with pytest.raises(RPCError, match="running"):
            await c.request("set", job_id=a, priority=50)
        with pytest.raises(RPCError, match="running"):
            await c.request("set", job_id=a, vram=4)
        await c.request("cancel", job_id=w)
        with pytest.raises(RPCError, match="cancelled"):
            await c.request("set", job_id=w, shared=True)
        await d.stop()
    run(scenario())


def test_set_shared_on_running_job_keeps_declared_vram_honest(tmp_path, monkeypatch):
    async def scenario():
        d, c = await _up(tmp_path, monkeypatch)
        a = await _submit(c, estimated_vram_gb=1.0)
        await wait_state(c, a, RUNNING)
        d._peaks[a] = int(6 * 1024**3)  # measured: it holds 6 GB, declared 1
        r = await c.request("set", job_id=a, shared=True)
        assert r["job"]["shared"] and r["job"]["estimated_vram_gb"] == 6.0
        await d.stop()
    run(scenario())


# ---- exclusive intent flag ------------------------------------------------------

def test_exclusive_conflicts_are_refused(tmp_path, monkeypatch):
    async def scenario():
        d, c = await _up(tmp_path, monkeypatch)
        with pytest.raises(RPCError, match="exclusive"):
            await _submit(c, exclusive=True, shared=True)
        with pytest.raises(RPCError, match="exclusive"):
            await _submit(c, exclusive=True, preemptible=True)
        x = await _submit(c, exclusive=True, timed=True)
        await wait_state(c, x, RUNNING)
        with pytest.raises(RPCError, match="exclusive"):
            await c.request("set", job_id=x, shared=True)
        await d.stop()
    run(scenario())


def test_cli_exclusive_flag_and_env(monkeypatch):
    monkeypatch.delenv("GPU_WAIT_EXCLUSIVE", raising=False)
    args = cli.build_parser().parse_args(["submit", "--exclusive", "--", "true"])
    spec = cli._build_spec(args)
    assert spec["exclusive"] and spec["timed"]
    args = cli.build_parser().parse_args(["submit", "--", "true"])
    assert "exclusive" not in cli._build_spec(args)
    monkeypatch.setenv("GPU_WAIT_EXCLUSIVE", "1")  # the gate's documented escape prefix
    assert cli._build_spec(args)["exclusive"]


def test_cli_set_parses_and_helps(capsys):
    a = cli.build_parser().parse_args(["set", "J", "--no-shared", "--preemptible", "--priority", "7", "--vram", "4"])
    assert (a.shared, a.preemptible, a.priority, a.vram) == (False, True, 7, 4.0)
    a = cli.build_parser().parse_args(["set", "J", "--shared", "--no-preemptible"])
    assert (a.shared, a.preemptible, a.priority, a.vram) == (True, False, None, None)
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["set", "J", "--help"])
    out = capsys.readouterr().out
    for flag in ("--shared", "--no-shared", "--preemptible", "--no-preemptible", "--priority", "--vram"):
        assert flag in out


# ---- 2. preemption by kill and requeue ----------------------------------------------

def test_waiting_exclusive_job_preempts_a_preemptible_one_and_it_requeues(tmp_path, monkeypatch):
    async def scenario():
        d, c = await _up(tmp_path, monkeypatch, preempt_wait_s=0.4)
        a = await _submit(c, preemptible=True)
        run_a = await wait_state(c, a, RUNNING)
        b = await _submit(c)  # exclusive by default
        await wait_state(c, b, RUNNING, timeout=8)
        st = await _status(c, a)
        assert st["job"]["state"] == WAITING and st["job"]["preemptions"] == 1
        msgs = [e.msg for e in d.db.events(a)]
        assert any("preempted by" in m for m in msgs) and any("requeued" in m for m in msgs)
        assert not d._terminal[a].is_set()  # the owner's `wait` keeps blocking: no resubmit needed
        await c.request("cancel", job_id=b)
        await wait_terminal(c, b)
        again = await wait_state(c, a, RUNNING, timeout=8)
        assert again["pid"] != run_a["pid"]
        await c.request("cancel", job_id=a)
        await wait_terminal(c, a)
        await d.stop()
    run(scenario())


def test_no_preemption_of_a_plain_job_or_before_the_wait(tmp_path, monkeypatch):
    async def plain():
        d, c = await _up(tmp_path, monkeypatch, preempt_wait_s=0.4)
        keep = await _submit(c)  # not preemptible
        await wait_state(c, keep, RUNNING)
        await _submit(c)
        await _stays(c, keep, RUNNING, 1.0)
        await d.stop()
    run(plain())

    async def early():
        sub = tmp_path / "early"
        sub.mkdir()
        d, c = await _up(sub, monkeypatch, preempt_wait_s=30)
        a = await _submit(c, preemptible=True)
        await wait_state(c, a, RUNNING)
        await _submit(c)
        await _stays(c, a, RUNNING, 0.6)
        await d.stop()
    run(early())


def test_shared_waiter_preempts_only_a_lower_priority_job(tmp_path, monkeypatch):
    async def scenario():
        d, c = await _up(tmp_path, monkeypatch, preempt_wait_s=0.3)
        a = await _submit(c, preemptible=True, priority=10)
        await wait_state(c, a, RUNNING)
        low = await _submit(c, shared=True, estimated_vram_gb=1.0, priority=0)
        await _stays(c, a, RUNNING, 1.0)
        assert (await _status(c, low))["job"]["state"] == WAITING
        high = await _submit(c, shared=True, estimated_vram_gb=1.0, priority=20)
        await wait_state(c, high, RUNNING, timeout=8)
        assert (await _status(c, a))["job"]["state"] == WAITING
        await d.stop()
    run(scenario())


def test_preemption_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "MAX_PREEMPTIONS", 0)

    async def scenario():
        d, c = await _up(tmp_path, monkeypatch, preempt_wait_s=0.2)
        a = await _submit(c, preemptible=True)
        await wait_state(c, a, RUNNING)
        await _submit(c)
        await _stays(c, a, RUNNING, 0.8)
        await d.stop()
    run(scenario())


def test_cancel_after_preemption_cancels_instead_of_requeueing(tmp_path, monkeypatch):
    async def scenario():
        d, c = await _up(tmp_path, monkeypatch, preempt_wait_s=0.2)
        a = await _submit(c, preemptible=True)
        await wait_state(c, a, RUNNING)
        await _submit(c)
        await wait_state(c, a, WAITING, timeout=8)
        await c.request("cancel", job_id=a)
        assert (await wait_terminal(c, a))["state"] == "cancelled"
        await d.stop()
    run(scenario())


def test_a_freshly_started_job_is_not_a_victim(tmp_path, monkeypatch):
    """Live 2026-11-29: a job admitted after a 12 min wait was stopped again 2 s later by another old waiter."""
    async def scenario():
        d, c = await _up(tmp_path, monkeypatch, preempt_wait_s=0.2, preempt_min_run_s=1.5)
        a = await _submit(c, preemptible=True)
        await wait_state(c, a, RUNNING)
        await _submit(c)
        await _stays(c, a, RUNNING, 1.0)  # waiter qualified long ago, victim has not run min_run yet
        await wait_state(c, a, WAITING, timeout=8)  # then it may be stopped
        await d.stop()
    run(scenario())


def test_equal_priority_shared_waiter_does_not_preempt(tmp_path, monkeypatch):
    """Aging must not turn equal-priority shared jobs into a round robin that throws work away."""
    async def scenario():
        d, c = await _up(tmp_path, monkeypatch, preempt_wait_s=0.2)
        a = await _submit(c, preemptible=True, priority=10)
        await wait_state(c, a, RUNNING)
        w = await _submit(c, shared=True, estimated_vram_gb=1.0, priority=10)
        d.db.update_job(w, submitted_at=time.time() - 3000)  # aged: effective priority 10 + 50
        await _stays(c, a, RUNNING, 1.0)
        assert (await _status(c, w))["job"]["state"] == WAITING
        await d.stop()
    run(scenario())


def test_daemon_parser_builds_and_helps(capsys):
    from gpuwaitingroom import daemon
    with pytest.raises(SystemExit) as e:
        daemon.main(["--help"])
    assert e.value.code == 0 and "--preempt-wait" in capsys.readouterr().out


# ---- 3. low-use downgrade ----------------------------------------------------------

def test_idle_exclusive_job_is_downgraded_to_shared_when_others_wait(tmp_path, monkeypatch):
    async def scenario():
        d, c = await _up(tmp_path, monkeypatch, busy=10, low_use_s=0.3)
        a = await _submit(c)
        await wait_state(c, a, RUNNING)
        b = await _submit(c, shared=True, estimated_vram_gb=1.0)
        await wait_state(c, b, RUNNING, timeout=8)
        assert (await _status(c, a))["job"]["shared"] is True
        assert any("downgraded to shared" in e.msg for e in d.db.events(a))
        await d.stop()
    run(scenario())


def test_busy_job_is_not_downgraded(tmp_path, monkeypatch):
    async def scenario():
        d, c = await _up(tmp_path, monkeypatch, busy=90, low_use_s=0.3)
        a = await _submit(c)
        await wait_state(c, a, RUNNING)
        b = await _submit(c, shared=True, estimated_vram_gb=1.0)
        await _stays(c, b, WAITING, 1.0)
        assert (await _status(c, a))["job"]["shared"] is False
        await d.stop()
    run(scenario())


@pytest.mark.parametrize("spec", [{"exclusive": True, "timed": True}, {"timed": True},
                                  {"label": "timed bench run"}, {"label": "Exclusive stint"},
                                  {"env": {"GPUWR_EXCLUSIVE": "1"}}])
def test_marked_job_is_never_downgraded(tmp_path, monkeypatch, spec):
    async def scenario():
        d, c = await _up(tmp_path, monkeypatch, busy=10, low_use_s=0.3)
        a = await _submit(c, **spec)
        await wait_state(c, a, RUNNING)
        b = await _submit(c, shared=True, estimated_vram_gb=1.0)
        await _stays(c, b, WAITING, 1.0)
        assert (await _status(c, a))["job"]["shared"] is False
        await d.stop()
    run(scenario())


# ---- 4. list flags ------------------------------------------------------------------

def test_flags_column():
    f = cli.flags
    assert f({"shared": False, "preemptible": False, "exclusive": False}) == "-"
    assert f({"shared": True, "preemptible": False, "exclusive": False}) == "S"
    assert f({"shared": True, "preemptible": True, "exclusive": False}) == "SP"
    assert f({"shared": False, "preemptible": False, "exclusive": True}) == "X"
    assert f({"shared": False, "preemptible": True, "exclusive": True}) == "PX"


def test_payload_carries_flags(tmp_path, monkeypatch):
    async def scenario():
        d, c = await _up(tmp_path, monkeypatch)
        x = await _submit(c, exclusive=True, timed=True)
        row = next(j for j in (await c.request("list"))["jobs"] if j["id"] == x)
        assert row["exclusive"] is True and row["shared"] is False and row["preemptible"] is False
        await d.stop()
    run(scenario())


def test_jobspec_pinned_markers():
    assert JobSpec(cmd=["x"], exclusive=True).pinned()
    assert JobSpec(cmd=["x"], timed=True).pinned()
    assert JobSpec(cmd=["x"], label="a timed run").pinned()
    assert JobSpec(cmd=["x"], env={"GPUWR_EXCLUSIVE": "1"}).pinned()
    assert not JobSpec(cmd=["x"]).pinned()


def test_cli_set_and_list_end_to_end(tmp_path, monkeypatch, capsys):
    """The way a user meets it: `gpu-wait set` and `gpu-wait list` against a live daemon."""
    monkeypatch.setenv("GPUWR_SOCKET", str(tmp_path / "gw.sock"))

    async def scenario():
        d, c = await _up(tmp_path, monkeypatch)
        a = await _submit(c)
        await wait_state(c, a, RUNNING)
        w = await _submit(c)
        assert await asyncio.to_thread(cli.main, ["set", w, "--shared", "--preemptible", "--vram", "2"]) == 0
        assert "flags SP" in capsys.readouterr().out
        assert await asyncio.to_thread(cli.main, ["set", w]) == 2
        assert await asyncio.to_thread(cli.main, ["set", w, "--priority", "999"]) == 1
        assert "priority out of range" in capsys.readouterr().err
        assert await asyncio.to_thread(cli.main, ["list"]) == 0
        out = capsys.readouterr().out
        assert "FLG" in out and any(line.split()[1] == w and " SP " in line for line in out.splitlines()[1:])
        assert await asyncio.to_thread(cli.main, ["status", w]) == 0
        assert "flags:     SP" in capsys.readouterr().out
        await d.stop()
    run(scenario())
