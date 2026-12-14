"""Daemon: asyncio Unix-socket server plus a 500 ms supervision tick.

Owns admission and lifecycle. SIGTERM stops admission and exits, leaving the
running job alive for re-attachment on restart (see _recover).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import time
from collections import deque
from pathlib import Path

from gpuwaitingroom import __version__, alerts, config, cpu, origin, procs, progress, runner, telemetry
from gpuwaitingroom.db import DB, acquire_daemon_lock, new_job_id
from gpuwaitingroom import models
from gpuwaitingroom.models import (CANCELLED, FAILED, RECLAIMING, RUNNING,
                                   STARTING, SUCCEEDED, TERMINAL, WAITING, Job,
                                   JobSpec, signal_of)
from gpuwaitingroom.protocol import encode
from gpuwaitingroom.scheduler import effective_priority, pick_next, rank, small_bonus, transition

log = logging.getLogger("gpuwaitd")


class DaemonError(Exception):
    pass


class BadRequest(Exception):
    """Malformed request: answered with its message, not logged as a fault."""


class UnknownJob(KeyError):
    """A request named a job id the db does not have."""


def _job_id(req: dict) -> str:
    try:
        return req["job_id"]
    except KeyError:
        raise BadRequest("job_id required") from None


class Daemon:
    def __init__(self, *, db_path=None, socket_path=None, runs_dir=None,
                 tick_s: float = config.TICK_S, strict_reclaim: bool = False,
                 reclaim_timeout_s: float = config.RECLAIM_TIMEOUT_S,
                 thermal_max_c: float | None = None, on_idle: str | None = None,
                 state_path: Path | None = None,
                 card_dir: str | None = None,
                 sample_interval_s: float = config.SAMPLE_INTERVAL_S,
                 idle_flag_s: float = config.IDLE_FLAG_MIN * 60,
                 cpu_reserve_threads: float = config.CPU_RESERVE_THREADS,
                 cpu_reserve_gb: float = config.CPU_RESERVE_GB,
                 alert_cfg: dict | None = None, notify=None,
                 preempt_wait_s: float = config.PREEMPT_WAIT_S,
                 preempt_min_run_s: float = config.PREEMPT_MIN_RUN_S,
                 low_use_s: float = config.LOW_USE_S,
                 low_use_busy_pct: float = config.LOW_USE_BUSY_PCT):
        self.db_path = Path(db_path or config.default_db())
        self.socket_path = Path(socket_path or config.default_socket())
        self.runs_dir = Path(runs_dir or config.default_runs_dir())
        self.tick_s = tick_s
        self.strict_reclaim = strict_reclaim
        self.reclaim_timeout_s = reclaim_timeout_s
        self.thermal_max_c = thermal_max_c
        self.on_idle_cmd = on_idle
        self._card_dir_override = card_dir
        self.sample_interval_s = sample_interval_s
        self.idle_flag_s = idle_flag_s
        self.preempt_wait_s = preempt_wait_s
        self.preempt_min_run_s = preempt_min_run_s
        self.low_use_s = low_use_s
        self.low_use_busy_pct = low_use_busy_pct
        # job_id -> monotonic start of the current stretch under low_use_busy_pct % GPU busy (memory only)
        self._low_since: dict[str, float] = {}
        # waiting jobs a preemption was made for: they outrank everything until they start
        self._owed: set[str] = set()
        self.db: DB | None = None
        self._lock_fd: int | None = None
        self._server = None
        self._client_writers: set[asyncio.StreamWriter] = set()
        self._tick_task: asyncio.Task | None = None
        # set to run the next tick now instead of after tick_s: a submit, cancel or
        # release, a job leader's exit (pidfd), or a job entering reclaim
        self._wake = asyncio.Event()
        # pid -> pidfd watched on the loop for a job leader's exit
        self._exit_fds: dict[int, int] = {}
        # job_id -> Event set once the job has a run dir (admitted) or ended; `logs --follow` waits on it
        self._started: dict[str, asyncio.Event] = {}
        # job_id -> VRAM bytes its tagged processes hold (DRM fdinfo, last process scan)
        self._fd_vram: dict[str, int] = {}
        # pid -> (monotonic checked, holds a GPU fd) for the state.json process scan
        self._gpu_fd_cache: dict[int, tuple[float, bool]] = {}
        self._stopping = asyncio.Event()
        self._stopped = asyncio.Event()
        # job_id -> Popen for supervised jobs; absent => re-attached job
        self._procs: dict[str, object] = {}
        # background kill tasks: held so the loop cannot garbage-collect them
        self._tasks: set[asyncio.Task] = set()
        # job_id -> asyncio.Event set when the job reaches a terminal state
        self._terminal: dict[str, asyncio.Event] = {}
        # job_id -> monotonic start of the reclaim wait
        self._reclaim_since: dict[str, float] = {}
        self._reclaim_warned: set[str] = set()
        # job_id -> monotonic time its leftover tagged processes got SIGTERM
        self._stragglers_termed: dict[str, float] = {}
        self._stragglers_killed: set[str] = set()
        # jobs whose exit status can never be known (daemon restarted)
        self._reattached: set[str] = set()
        # preempted job ids awaiting SIGCONT when the preemptor ends (phase 10a)
        self._preempted: list[str] = []
        # wall time a preempted job was stopped at, and stopped seconds so far:
        # stopped time does not count toward --timeout
        self._paused_at: dict[str, float] = {}
        self._paused_s: dict[str, float] = {}
        # waiting jobs notified as dependency-blocked (phase 10d)
        self._dep_notified: set[str] = set()
        self._deferred: set[str] = set()  # waiting jobs held back by `gpu-wait defer` (memory only)
        # telemetry (Phase 2): sampler, ring, baseline, per-job peak tracking
        self._sampler: telemetry.Sampler | None = None
        self._pdev: str | None = None  # PCI address of the sampled card
        self._telemetry_enabled = False
        self._ring: deque = deque(
            maxlen=max(1, int(config.RING_MINUTES * 60 / sample_interval_s)))
        self._latest_sample: dict | None = None
        self._last_sample_time: float | None = None
        self._baseline_bytes: int | None = None
        self._baseline_samples: list[int] = []
        self._collecting_baseline = True
        self._idle_since: float | None = None
        self._kfd_baseline: set[int] = set()
        self._outside_base = 0  # VRAM held outside the queue when the baseline was measured
        self._own_cgroup = cpu.cgroup_dir(os.getpid())
        self._peaks: dict[str, float] = {}
        # job_id -> {"busy_sum", "n", "idle_s", "idle_since"} while running;
        # in memory only, so a daemon restart restarts the count
        self._usage: dict[str, dict] = {}
        # job_id -> cgroup oom_kill counter at spawn (OOM cause detection)
        self._oom_at_start: dict[str, int | None] = {}
        # job_id -> {"leftovers": [...], "vram_delta_gb": float} for the last
        # failed reclaim readiness check (feeds the enhanced timeout warning
        # and the `gpu` op's reclaim payload)
        self._reclaim_info: dict[str, dict] = {}
        # waiting jobs already notified about a thermal hold (one event, not spam)
        self._thermal_notified: set[str] = set()
        # waiting jobs already notified about a deadline escalation (one event)
        self._deadline_notified: set[str] = set()
        self._wall_guess: dict[str, float | None] = {}  # job id -> predicted wall s (small-job bonus)
        # queue was idle and the on-idle hook already fired for this idle stretch
        self._idle_fired = False
        self.state_path: Path | None = state_path
        self._last_state_write = 0.0
        # cpu room: sampler, latest sample, ring, per-job accounting
        self.cpu_reserve_threads = cpu_reserve_threads
        self.cpu_reserve_gb = cpu_reserve_gb
        self._cpu: cpu.CpuSampler | None = None
        self._cpu_latest: dict = {}
        self._cpu_ring: deque = deque(
            maxlen=max(1, int(config.RING_MINUTES * 60 / sample_interval_s)))
        self._cpu_rows: list[dict] = []  # per-process rows of the last sample
        self._cpu_last_sample: float | None = None
        # job_id -> {"cpu_s", "peak_rss", "energy_j", "cores_now"} while running, any room
        self._cpu_usage: dict[str, dict] = {}
        # waiting jobs already told why they wait (one event per reason), either room
        self._cpu_notified: dict[str, str] = {}
        # job_id -> PSS bytes of its processes, refreshed every PSS_INTERVAL_S off the tick
        self._pss: dict[str, int] = {}
        self._pss_last: float | None = None
        self._pss_busy = False
        # forgotten-job and RAM alerts (alerts.py): thresholds, de-duplication, owner checks
        self.alert_cfg = alert_cfg if alert_cfg is not None else alerts.load()
        self._alerter = alerts.Alerter(notify or alerts.notify_send, enabled=self.alert_cfg["notify"],
                                       log_path=self.db_path.parent / "alerts.log")
        self._alert_last: float | None = None
        self._owner_last: float | None = None
        self._owner_gone: dict[str, str | None] = {}
        self._orphan_last: float | None = None

    # ------------------------------------------------------------------ ops

    async def handle_line(self, writer, line: bytes) -> bool:
        """Dispatch one request; returns False to close the connection."""
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            writer.write(encode({"ok": False, "error": "invalid JSON"}))
            return True
        op = req.get("op")
        if op in _WAKE_OPS:
            self._wake.set()  # the next admission pass runs now, not up to tick_s later
        try:
            if op == "submit":
                await self._respond(writer, self.op_submit(req))
            elif op == "status":
                await self._respond(writer, self.op_status(req))
            elif op == "list":
                await self._respond(writer, self.op_list(req))
            elif op == "cancel":
                await self._respond(writer, await self.op_cancel(req))
            elif op in ("defer", "resume"):
                await self._respond(writer, self.op_defer(req, op == "defer"))
            elif op == "set":
                await self._respond(writer, self.op_set(req))
            elif op == "wait":
                await self._respond(writer, await self.op_wait(req))
            elif op == "logs":
                return await self.op_logs(writer, req)
            elif op == "gpu":
                await self._respond(writer, self.op_gpu(req))
            elif op == "cpu":
                await self._respond(writer, self.op_cpu(req))
            elif op == "hold":
                await self._respond(writer, self.op_hold(req))
            elif op == "release":
                await self._respond(writer, self.op_release(req))
            elif op == "predict":
                await self._respond(writer, self.op_predict(req))
            elif op == "stats":
                await self._respond(writer, self.op_stats(req))
            elif op == "version":
                await self._respond(writer, {"ok": True, "version": __version__})
            else:
                await self._respond(writer, {"ok": False, "error": f"unknown op: {op}"})
        except ConnectionError:
            # the client went away mid-reply (Ctrl+C on `gpu-wait run`): not an error
            log.debug("client disconnected during op %s", op)
            return False
        except UnknownJob:
            await self._respond(writer, {"ok": False, "error": "unknown job_id"})
        except BadRequest as exc:
            await self._respond(writer, {"ok": False, "error": str(exc)})
        except Exception as exc:  # never kill the server on a bad request
            log.exception("op %s failed", op)
            try:
                await self._respond(writer, {"ok": False,
                                             "error": f"{type(exc).__name__}: {exc}"})
            except ConnectionError:
                return False
        return True

    async def _respond(self, writer, resp: dict):
        writer.write(encode(resp))
        await writer.drain()

    def op_submit(self, req: dict) -> dict:
        try:
            spec = JobSpec.from_dict(req["spec"])
        except (KeyError, TypeError):
            return {"ok": False, "error": "spec object required"}
        err = spec.validate()
        if err:
            return {"ok": False, "error": err}
        hold = self.db.get_hold(spec.room)
        if hold and not spec.override:
            return {"ok": False,
                    "error": f"{spec.room.upper()} held: {hold['reason']} "
                             f"(use --override LABEL to run anyway)"}
        if spec.room == "cpu":
            cores, mem = self._cpu_declared(spec)
            b_cores, b_mem = self._cpu_budget()
            if cores > b_cores or mem > b_mem:
                return {"ok": False,
                        "error": f"declares {cores:g} threads / {mem:g} GB; the cpu room "
                                 f"holds at most {b_cores:g} threads / {b_mem:g} GB"}
        elif spec.mem_gb is not None and spec.mem_gb > self._cpu_budget()[1]:
            return {"ok": False, "error": f"declares {spec.mem_gb:g} GB RAM; at most "
                                          f"{self._cpu_budget()[1]:g} GB (RAM minus the desktop reserve)"}
        if spec.after and self.db.get_job(spec.after) is None:
            return {"ok": False, "error": f"after job {spec.after} does not exist"}
        job = Job(id=new_job_id(), kind=spec.kind, state=WAITING,
                  priority=spec.priority, submitted_at=time.time(), spec=spec)
        self.db.insert_job(job)
        self.db.add_event(job.id, WAITING, f"submitted by {spec.client}")
        self._ensure_terminal(job.id)
        return {"ok": True, "job_id": job.id, "state": WAITING}

    def _payload(self, job: Job, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        eff = effective_priority(job, now) + self._boosts(now).get(job.id, 0)
        return {
            "id": job.id,
            "kind": job.kind,
            "state": job.state,
            "priority": job.priority,
            "effective_priority": eff,
            "submitted_at": job.submitted_at,
            "started_at": job.started_at,
            "ended_at": job.ended_at,
            "exit_code": job.exit_code,
            "error": job.error,
            "pid": job.pid,
            "pgid": job.pgid,
            "run_dir": job.run_dir,
            "estimated_vram_gb": job.spec.estimated_vram_gb,
            "timeout_s": job.spec.timeout_s,
            "deadline": job.spec.deadline,
            "preemptible": job.spec.preemptible,
            "shared": job.spec.shared,
            "exclusive": job.spec.exclusive or job.spec.timed,
            "preemptions": job.preemptions or 0,
            "after": job.spec.after,
            "override": job.spec.override,
            "client": job.spec.client,
            "lease_holder": job.spec.lease_holder,
            "cmd": " ".join(job.spec.cmd) if job.kind == "job" else None,
            "cwd": job.spec.cwd,
            "room": job.spec.room,
            "cores": job.spec.cores,
            "mem_gb": job.spec.mem_gb,
            "cpu": self._cpu_payload(job),
            **_describe(job),
            "peak_vram_gb": job.peak_vram_gb,
            "wall_s": job.wall_s,
            "cause": job.end_cause,
            "caps": {k: getattr(job, k) for k in telemetry.CAP_KEYS},
            "progress": self._progress(job, now),
            **self._usage_payload(job),
        }

    def _progress(self, job: Job, now: float) -> dict | None:
        if job.state != RUNNING or job.kind != "job" or not job.started_at:
            return None
        fp = job.fingerprint or telemetry.fingerprint_of(job.spec.cmd)
        return progress.estimate(job.run_dir, now - job.started_at, now,
                                 telemetry.predict_wall(self.db, fp), job.spec.timeout_s)

    def _usage_payload(self, job: Job) -> dict:
        """Busy/idle figures: live accumulators while running, stored columns after."""
        u = self._usage.get(job.id)
        if u is None:
            return {"mean_busy_pct": job.mean_busy_pct, "idle_s": job.idle_s,
                    "idle_streak_s": None, "idle_flag": False}
        streak = time.monotonic() - u["idle_since"] if u["idle_since"] is not None else 0.0
        return {"mean_busy_pct": round(u["busy_sum"] / u["n"], 1) if u["n"] else None,
                "idle_s": round(u["idle_s"], 1), "idle_streak_s": round(streak, 1),
                "idle_flag": streak >= self.idle_flag_s}

    def _cpu_payload(self, job: Job) -> dict:
        """CPU seconds, peak RSS and energy: live while running, stored after."""
        u = self._cpu_usage.get(job.id)
        if u is None:
            return {"cpu_s": job.cpu_s, "peak_rss_gb": job.peak_rss_gb,
                    "energy_wh": job.energy_wh, "cores_now": None, "rss_gb": None, "pss_gb": None}
        pss = self._pss.get(job.id)
        return {"cpu_s": round(u["cpu_s"], 1), "peak_rss_gb": round(u["peak_rss"] / 1024**3, 3),
                "energy_wh": round(u["energy_j"] / 3600, 3), "cores_now": u.get("cores_now"),
                "rss_gb": round(u.get("rss_now", 0) / 1024**3, 3),
                "pss_gb": round(pss / 1024**3, 3) if pss is not None else None}

    def op_status(self, req: dict) -> dict:
        job = self.db.get_job(_job_id(req))
        if job is None:
            raise UnknownJob(req["job_id"])
        events = [{"id": e.id, "ts": e.ts, "state": e.state, "msg": e.msg}
                  for e in self.db.events(job.id, limit=5)]
        return {"ok": True, "job": self._payload(job), "events": events,
                "hold": self._hold_payload(job.spec.room)}

    def op_list(self, req: dict) -> dict:
        state, room = req.get("state"), req.get("room")
        # a filtered list reads only its state's rows: agents poll `--state
        # running`, and the full history is thousands of rows to parse for none
        waiting = self.db.list_jobs(state=WAITING)
        jobs = waiting if state == WAITING else self.db.list_jobs(state=state)
        jobs = [j for j in jobs if room is None or j.spec.room == room]
        now = time.time()
        order = {}
        for r in models.ROOMS:  # queue positions count within a room
            order.update({j.id: i for i, j in enumerate(_pick_order([j for j in waiting if j.spec.room == r], now))})
        rows = []
        for j in jobs:
            p = self._payload(j, now)
            p["queue_position"] = order.get(j.id)
            rows.append(p)
        return {"ok": True, "jobs": rows, "memory": self._memory_payload(),
                "queue_depth": len([j for j in waiting if room is None or j.spec.room == room]),
                "hold": self._hold_payload(room or "gpu"),
                "caps": self._sampler.caps() if self._sampler is not None and room != "cpu" else None}

    def op_hold(self, req: dict) -> dict:
        reason = req.get("reason")
        if not reason:
            return {"ok": False, "error": "reason required"}
        rooms = _rooms(req)
        for room in rooms:
            h = self.db.set_hold(reason, room)
            log.info("%s held: %s", room, reason)
        return {"ok": True, "reason": h["reason"], "held_at": h["held_at"], "rooms": list(rooms)}

    def op_release(self, req: dict) -> dict:
        released = {}
        for room in _rooms(req):
            h = self.db.get_hold(room)
            self.db.clear_hold(room)
            if h is not None:
                released[room] = h["reason"]
                log.info("%s hold released: %s", room, h["reason"])
        return {"ok": True, "was_held": bool(released),
                "reason": next(iter(released.values()), None), "rooms": list(released)}

    def _hold_payload(self, room: str = "gpu") -> dict:
        h = self.db.get_hold(room)
        return {"active": h is not None,
                "reason": h["reason"] if h else None,
                "held_at": h["held_at"] if h else None}

    def op_stats(self, req: dict) -> dict:
        """Aggregate terminal jobs: totals, queue wait, and per-fingerprint rows."""
        days = req.get("days")
        since = time.time() - float(7 if days is None else days) * 86400
        limit = int(req.get("limit") if req.get("limit") is not None else 20)
        room = req.get("room")
        jobs = [j for j in self.db.list_jobs()
                if j.state in TERMINAL and j.ended_at and j.ended_at >= since
                and (room is None or j.spec.room == room)]
        by_fp: dict[str, list] = {}
        for j in jobs:
            by_fp.setdefault(j.fingerprint or "-", []).append(j)

        def med(xs):
            xs = sorted(x for x in xs if x is not None)
            return xs[len(xs) // 2] if xs else None

        rows = []
        for fp, js in by_fp.items():
            ok = [j for j in js if j.state == SUCCEEDED]
            rows.append({
                "fingerprint": fp,
                "cmd": " ".join(js[0].spec.cmd)[:200] if js[0].kind == "job" else None,
                "title": _describe(js[0])["title"],
                "repo": js[0].spec.origin.get("repo"),
                "client": js[0].spec.client,
                "runs": len(js),
                "succeeded": len(ok),
                "failed": sum(j.state == FAILED for j in js),
                "cancelled": sum(j.state == CANCELLED for j in js),
                "median_wall_s": med([j.wall_s for j in ok]),
                "total_wall_s": sum(j.wall_s or 0 for j in js),
                "median_peak_vram_gb": med([j.peak_vram_gb for j in ok]),
                "median_queue_wait_s": med([j.started_at - j.submitted_at
                                            for j in js if j.started_at]),
            })
        rows.sort(key=lambda r: r["total_wall_s"], reverse=True)
        causes: dict[str, dict] = {}
        for j in jobs:
            c = causes.setdefault(j.end_cause, {"jobs": 0, "gpu_s": 0.0})
            c["jobs"] += 1
            c["gpu_s"] += j.wall_s or 0
        lost = [j for j in jobs if j.state in (FAILED, CANCELLED)]
        lost.sort(key=lambda j: j.ended_at, reverse=True)
        recent_lost = int(req.get("recent_lost") if req.get("recent_lost") is not None else 5)
        return {
            "ok": True, "days": (time.time() - since) / 86400,
            "jobs": len(jobs),
            "succeeded": sum(j.state == SUCCEEDED for j in jobs),
            "failed": sum(j.state == FAILED for j in jobs),
            "cancelled": sum(j.state == CANCELLED for j in jobs),
            "busy_s": sum(j.wall_s or 0 for j in jobs),
            "lost_s": sum(j.wall_s or 0 for j in lost),
            "causes": causes,
            "recent_lost": [{"id": j.id, "state": j.state, "cause": j.end_cause,
                             "error": j.error, "exit_code": j.exit_code,
                             "wall_s": j.wall_s, "ended_at": j.ended_at,
                             "cmd": " ".join(j.spec.cmd)[:200] if j.kind == "job" else None}
                            for j in lost[:recent_lost]],
            "median_queue_wait_s": med([j.started_at - j.submitted_at
                                        for j in jobs if j.started_at]),
            "rows": rows[:limit],
        }

    def op_gpu(self, req: dict) -> dict:
        sample = self._latest_sample or {}
        temp_milli = sample.get("temp_milli")
        power = sample.get("power_watts")
        reclaiming = [j for j in self._active("gpu") if j.state == RECLAIMING]
        rjob = reclaiming[0] if reclaiming else None
        info = self._reclaim_info.get(rjob.id, {}) if rjob else {}
        reclaim = {
            "active": rjob is not None,
            "job_id": rjob.id if rjob else None,
            "leftovers": info.get("leftovers", []),
            "vram_delta_gb": info.get("vram_delta_gb"),
            "hold": bool(rjob and self.strict_reclaim and rjob.id in self._reclaim_warned),
        }
        return {
            "ok": True,
            "ts": time.time(),
            "vram_used": sample.get("vram_used"),
            "vram_total": sample.get("vram_total"),
            "busy_percent": sample.get("busy_percent"),
            "temp_c": round(temp_milli / 1000, 1) if temp_milli is not None else None,
            "junction_c": (round(sample["junction_milli"] / 1000, 1) if sample.get("junction_milli") is not None
                           else None),
            "mem_temp_c": (round(sample["mem_temp_milli"] / 1000, 1) if sample.get("mem_temp_milli") is not None
                           else None),
            "power_w": round(power, 1) if power is not None else None,
            "baseline_bytes": self._baseline_bytes,
            "ring": list(self._ring),
            "reclaim": reclaim,
            "hold": self._hold_payload(),
            "thermal_hold": self._thermal_hold_active(),
            "budget_bytes": self._budget_bytes(),
            "declared_bytes": sum(self._declared_bytes(j) for j in self._active("gpu")
                                  if j.state == RUNNING),
            "caps": self._sampler.caps() if self._sampler is not None else None,
            "memory": self._memory_payload(),
            "alerts": self._alerter.payload(),
        }

    def _memory_payload(self) -> dict:
        """VRAM and system RAM side by side: what `list`, `gpu` and the widget show."""
        s, g = self._cpu_latest, self._latest_sample or {}
        free = self._ram_free_bytes()
        return {"vram_used": g.get("vram_used"), "vram_total": g.get("vram_total"),
                "mem_total": s.get("mem_total"), "mem_available": s.get("mem_available"),
                "swap_total": s.get("swap_total"), "swap_used": s.get("swap_used"),
                "psi_some": s.get("psi_some"), "psi_full": s.get("psi_full"),
                "ram_free_gb": round(free / 1024**3, 1) if free is not None else None}

    def op_cpu(self, req: dict) -> dict:
        b_cores, b_mem = self._cpu_budget()
        running = [j for j in self._active("cpu") if j.state == RUNNING]
        return {"ok": True, "ts": time.time(), **self._cpu_latest, "ring": list(self._cpu_ring),
                "budget_cores": b_cores, "budget_mem_gb": b_mem,
                "declared_cores": sum(self._cpu_declared(j.spec)[0] for j in running),
                "declared_mem_gb": sum(self._cpu_declared(j.spec)[1] for j in running),
                "hold": self._hold_payload("cpu"), "igpu": cpu.igpu()}

    def op_predict(self, req: dict) -> dict:
        """Dry-run admission estimate; inserts no job row."""
        try:
            spec = JobSpec.from_dict(req["spec"])
        except (KeyError, TypeError):
            return {"ok": False, "error": "spec object required"}
        err = spec.validate()
        if err:
            return {"ok": False, "error": err}
        now = time.time()
        fp = telemetry.fingerprint_of(spec.cmd) if spec.cmd else ""
        predicted_vram = spec.estimated_vram_gb
        if predicted_vram is None and fp:
            predicted_vram, _ = telemetry.predict_peak(self.db, fp)
        waiting = [j for j in self.db.list_jobs(state=WAITING) if j.spec.room == spec.room]
        ahead = [j for j in _pick_order(waiting, now)
                 if effective_priority(j, now) >= spec.priority]
        wait_s = 0.0
        for j in ahead:
            jfp = telemetry.fingerprint_of(j.spec.cmd) if j.spec.cmd else ""
            wait_s += (telemetry.predict_wall(self.db, jfp) if jfp else None) or 0.0
        running = [j for j in self._active(spec.room) if j.state == RUNNING]
        if running:
            rj = running[0]
            rfp = telemetry.fingerprint_of(rj.spec.cmd) if rj.spec.cmd else ""
            rwall = (telemetry.predict_wall(self.db, rfp) if rfp else None) or 0.0
            elapsed = now - rj.started_at if rj.started_at else 0.0
            wait_s += max(0.0, rwall - elapsed)
        return {
            "ok": True,
            "queue_position": len(ahead) + (1 if running else 0),
            "predicted_start_s": wait_s,
            "predicted_vram_gb": predicted_vram,
        }

    def op_defer(self, req: dict, on: bool) -> dict:
        """Hold one waiting job back from admission (defer) or let it compete again (resume)."""
        job = self.db.get_job(_job_id(req))
        if job is None:
            raise UnknownJob(req["job_id"])
        if job.state != WAITING:
            return {"ok": False, "error": f"job {job.id} is {job.state}, only a waiting job can be deferred"}
        who = req.get("client") or "api"
        if on:
            self._deferred.add(job.id)
        else:
            self._deferred.discard(job.id)
        self.db.add_event(job.id, WAITING, f"{'deferred' if on else 'resumed'} by {who}")
        return {"ok": True, "job_id": job.id, "deferred": on}

    def op_set(self, req: dict) -> dict:
        """Change flags of a waiting job (all) or a running job (shared, preemptible only); the next
        admission pass honours it. Logged as an event; persisted in the spec."""
        job = self.db.get_job(_job_id(req))
        if job is None:
            raise UnknownJob(req["job_id"])
        who = req.get("client") or "api"
        changes = {k: req[k] for k in ("shared", "preemptible", "priority", "vram") if req.get(k) is not None}
        if not changes:
            raise BadRequest("nothing to set: give --shared/--no-shared, --preemptible/--no-preemptible, "
                             "--priority or --vram")
        running = job.state == RUNNING and job.kind == "job"
        if job.state != WAITING and not running:
            raise BadRequest(f"job {job.id} is {job.state}: only a waiting or running job can be changed")
        if running and set(changes) - {"shared", "preemptible"}:
            raise BadRequest(f"job {job.id} is running: only --shared and --preemptible can change "
                             f"(not {', '.join(sorted(set(changes) - {'shared', 'preemptible'}))})")
        for k in ("shared", "preemptible"):
            if k in changes and not isinstance(changes[k], bool):
                raise BadRequest(f"{k} must be true or false")
        if "priority" in changes and (not isinstance(changes["priority"], int) or isinstance(changes["priority"], bool)
                                      or not models.MIN_PRIORITY <= changes["priority"] <= models.MAX_PRIORITY):
            raise BadRequest(f"priority out of range {models.MIN_PRIORITY}..{models.MAX_PRIORITY}")
        if "vram" in changes and (isinstance(changes["vram"], bool) or not isinstance(changes["vram"], (int, float))
                                  or changes["vram"] <= 0):
            raise BadRequest("vram must be a positive number of GB")
        spec = JobSpec.from_dict(job.spec.to_dict())
        was = {"shared": spec.shared, "preemptible": spec.preemptible, "priority": spec.priority,
               "vram": spec.estimated_vram_gb}
        for k in ("shared", "preemptible", "priority"):
            if k in changes:
                setattr(spec, k, changes[k])
        if "vram" in changes:
            spec.estimated_vram_gb = float(changes["vram"])
        if spec.flag_conflict():
            raise BadRequest(spec.flag_conflict())
        if running and spec.shared:
            self._declare_measured(job, spec)  # others will join on its declaration: it must not undercount
        self.db.update_spec(job.id, spec)
        now_ = {"shared": spec.shared, "preemptible": spec.preemptible, "priority": spec.priority,
                "vram": spec.estimated_vram_gb}
        diff = ", ".join(f"{k} {was[k]} -> {now_[k]}" for k in now_ if was[k] != now_[k]) or "no change"
        self.db.add_event(job.id, job.state, f"set by {who}: {diff}")
        if job.run_dir:
            try:
                (Path(job.run_dir) / "spec.json").write_text(json.dumps(spec.to_dict(), indent=2))
            except OSError:
                pass
        return {"ok": True, "job": self._payload(self.db.get_job(job.id))}

    def _declare_measured(self, job: Job, spec: JobSpec):
        """Raise a job's declared VRAM to the peak measured so far (never lower it)."""
        peak = self._peaks.get(job.id, 0) / 1024**3
        spec.estimated_vram_gb = round(max(self._declared_bytes(job) / 1024**3, peak), 3)

    async def op_cancel(self, req: dict) -> dict:
        job = self.db.get_job(_job_id(req))
        if job is None:
            raise UnknownJob(req["job_id"])
        who = f"cancelled by {req.get('client') or 'api'}"
        if job.state == WAITING:
            transition(self.db, job.id, CANCELLED, msg=who, ended_at=time.time(),
                       cause=models.CAUSE_CANCELLED, error=who)
            self._terminal_event(job.id).set()  # `wait` and `logs --follow` on it return now
            self._forget(job.id)
            return {"ok": True, "job_id": job.id, "state": CANCELLED}
        if job.state in (STARTING, RUNNING, RECLAIMING):
            if job.state == RECLAIMING:
                if job.end_state in (None, WAITING):  # WAITING: preempted and about to requeue; cancel wins
                    self.db.update_job(job.id, end_state=CANCELLED,
                                       cause=models.CAUSE_CANCELLED, error=who)
                    self.db.add_event(job.id, CANCELLED, f"{who} during reclaim")
                return {"ok": True, "job_id": job.id, "state": "cancelling"}
            # mark the outcome first: the supervisor honours end_state on exit
            self.db.update_job(job.id, end_state=CANCELLED,
                               cause=models.CAUSE_CANCELLED, error=who)
            self.db.add_event(job.id, CANCELLED, who)
            await self._kill(job)
            return {"ok": True, "job_id": job.id, "state": "cancelling"}
        return {"ok": True, "job_id": job.id, "state": job.state,
                "already_terminal": True}

    async def op_wait(self, req: dict) -> dict:
        job_id = _job_id(req)
        timeout = req.get("timeout")
        job = self.db.get_job(job_id)
        if job is None:
            raise UnknownJob(job_id)
        ev = self._ensure_terminal(job_id)
        if job.state not in TERMINAL:
            try:
                await asyncio.wait_for(ev.wait(), timeout)
            except asyncio.TimeoutError:
                return {"ok": False, "error": "wait timed out", "job_id": job_id}
        job = self.db.get_job(job_id)
        result = self._payload(job)
        result["result_json"] = str(self._result_path(job_id))
        result["ok"] = True
        return result

    async def op_logs(self, writer, req: dict) -> bool:
        job_id = _job_id(req)
        job = self.db.get_job(job_id)
        follow = bool(req.get("follow"))
        if job is not None and not job.run_dir and follow:
            # a queued job: block until it is admitted (run dir) or ends unrun, instead of
            # answering "no log output yet" and having the client poll
            while job is not None and not job.run_dir and job.state not in TERMINAL:
                ev = self._ensure_started(job_id)
                try:
                    await asyncio.wait_for(ev.wait(), 5.0)
                except TimeoutError:
                    pass  # re-check the row (a path that set no event)
                job = self.db.get_job(job_id)
            if job is not None and not job.run_dir:  # cancelled or failed while waiting: nothing to stream
                try:
                    await self._respond(writer, {"ok": True, "done": True, "state": job.state})
                except ConnectionError:
                    return False
                return True
        if job is None or not job.run_dir:
            await self._respond(writer, {"ok": False, "error": "no log output yet"})
            return True
        tail = int(req.get("tail") or 100)
        base = Path(job.run_dir)
        try:
            if not follow:
                for name in ("stdout.log", "stderr.log"):
                    for chunk in _tail_chunks(base / name, tail):
                        writer.write(encode({"ok": True, "text": chunk}))
                writer.write(encode({"ok": True, "done": True}))
                await writer.drain()
                return True
            # `gpu-wait run` attaches AFTER submitting, so anything the job
            # printed before the follower arrived is already on disk. Starting
            # the offsets at the current size silently dropped exactly that
            # head -- the first lines of a run, which is where a job prints the
            # parameters a caller reads back. Follow from 0 unless the client
            # explicitly wants tail-then-follow.
            start_at_end = bool(req.get("since_end"))
            offsets = {name: (_size(base / name) if start_at_end else 0)
                       for name in ("stdout.log", "stderr.log")}
            # a client whose stream broke resumes where it was (each chunk names its stream and end offset)
            offsets.update({k: int(v) for k, v in (req.get("offsets") or {}).items() if k in offsets})
            while True:
                for name in ("stdout.log", "stderr.log"):
                    path = base / name
                    size = _size(path)
                    if size > offsets[name]:
                        with open(path, "rb") as f:
                            f.seek(offsets[name])
                            data = f.read()
                        offsets[name] = size
                        if data:
                            writer.write(encode({"ok": True, "stream": name, "end": size,
                                                 "text": data.decode(errors="replace")}))
                fresh = self.db.get_job(job_id)
                done = fresh is not None and fresh.state in TERMINAL
                all_eof = all(_size(base / n) <= offsets[n]
                              for n in ("stdout.log", "stderr.log"))
                if done and all_eof:
                    writer.write(encode({"ok": True, "done": True}))
                    await writer.drain()
                    return True
                if not done:
                    # new output is polled every tick_s * 2; the end of the job wakes this at once
                    try:
                        await asyncio.wait_for(self._ensure_terminal(job_id).wait(), self.tick_s * 2)
                    except TimeoutError:
                        pass
        except (ConnectionResetError, BrokenPipeError):
            return False

    # ------------------------------------------------------------- lifecycle

    async def start(self):
        self.db = DB(self.db_path)
        self._lock_fd = acquire_daemon_lock(self.db_path)
        if self._lock_fd < 0:
            raise DaemonError(f"another daemon holds {self.db_path}")
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        card_dir = (self._card_dir_override if self._card_dir_override is not None
                    else telemetry.detect_card_dir())
        self._sampler = telemetry.Sampler(card_dir)
        self._telemetry_enabled = not self._sampler.disabled
        self._pdev = telemetry.pci_address(card_dir)
        self._kfd_baseline = telemetry.kfd_holder_pids()
        self._cpu = cpu.CpuSampler()
        self._recover()
        if self.socket_path.exists():
            self.socket_path.unlink()  # we hold the lock: any socket is stale
        self._server = await asyncio.start_unix_server(
            self._accept, path=str(self.socket_path))
        os.chmod(self.socket_path, 0o600)
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, self.request_stop)
            except (NotImplementedError, RuntimeError):
                pass
        self._tick_task = asyncio.create_task(self._tick_loop())
        log.info("gpu-waitd %s on %s (db %s)", __version__, self.socket_path,
                 self.db_path)
        _sd_notify(b"READY=1")  # Type=notify units start dependants only now

    async def run_forever(self):
        await self.start()
        await self._stopping.wait()
        await self.stop()

    def request_stop(self):
        if not self._stopping.is_set():
            log.info("stopping admission; running jobs left for recovery")
            self._stopping.set()

    async def stop(self):
        """Graceful stop: running jobs stay alive for re-attachment."""
        if self._server is not None:
            self._server.close()
            # long-lived `wait`/`logs` streams (resident wrappers) would block
            # wait_closed forever; drop them, clients reconnect.
            # Server.close_clients() exists only on Python 3.14+; older
            # versions close the tracked client writers instead.
            close_clients = getattr(self._server, "close_clients", None)
            if close_clients is not None:
                close_clients()
            else:
                for writer in list(self._client_writers):
                    writer.close()
            await self._server.wait_closed()
            self._server = None
        if self._tick_task is not None:
            self._tick_task.cancel()
            try:
                await self._tick_task
            except asyncio.CancelledError:
                pass
            self._tick_task = None
        for pid in list(self._exit_fds):
            self._unwatch_exit(pid)
        try:
            self.socket_path.unlink(missing_ok=True)
        except OSError:
            pass
        if self.db is not None:
            self.db.close()
            self.db = None
        if self._lock_fd is not None:
            os.close(self._lock_fd)
            self._lock_fd = None
        self._stopped.set()

    async def _accept(self, reader, writer):
        self._client_writers.add(writer)
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                keep = await self.handle_line(writer, line)
                if not keep:
                    break
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            self._client_writers.discard(writer)
            writer.close()
            try:
                await writer.wait_closed()
            except ConnectionError:
                pass

    async def _tick_loop(self):
        while not self._stopping.is_set():
            try:
                try:
                    await asyncio.wait_for(self._wake.wait(), self.tick_s)
                except TimeoutError:
                    pass
                self._wake.clear()  # before the tick: a wake set during it runs the next one at once
                self._tick()
            except asyncio.CancelledError:
                break
            except Exception:
                log.exception("tick failed")

    def _tick(self):
        now = time.time()
        self._maybe_sample()
        self._maybe_sample_cpu()
        for job in self.db.active_jobs():
            if job.state == RUNNING and job.kind == "job":
                self._supervise(job, now)
            elif job.state == RUNNING and job.kind == "lease":
                self._supervise_lease(job, now)
            elif job.state == RECLAIMING:
                self._step_reclaim(job)
        self._resume_preempted(now)
        self._admit(now)
        self._after_tick(now)

    # ---- supervision

    def _supervise(self, job: Job, now: float):
        proc = self._procs.get(job.id)
        if proc is not None:
            exit_code = proc.poll()
            if exit_code is not None:
                self._on_exit(job, exit_code)
                return
        elif job.id in self._reattached:
            if not runner.pid_alive(job.pid or -1):
                # exited while the daemon was away; status unknowable
                self._on_exit(job, None)
                return
        else:
            return  # no proc, not re-attached: nothing to supervise
        self._check_timeout(job, now)

    def _supervise_lease(self, job: Job, now: float):
        """Slot accounting for leases; heartbeat enforcement arrives Phase 3.

        A lease has no process to exit, so once cancel or timeout has set its
        end state it leaves `running` here (it used to hold the slot forever)."""
        if job.end_state is not None:
            self._to_reclaim(job, f"lease ended ({job.end_state})")
            return
        self._check_timeout(job, now)

    def _check_timeout(self, job: Job, now: float):
        if job.end_state is None and job.spec.timeout_s and job.started_at:
            if now >= job.started_at + job.spec.timeout_s + self._paused(job.id, now):
                self.db.update_job(job.id, end_state=FAILED, error="timeout",
                                   cause=models.CAUSE_TIMEOUT)
                self.db.add_event(job.id, FAILED,
                                  f"timeout after {job.spec.timeout_s}s; killing tree")
                self._spawn_task(self._kill(job), f"timeout kill of {job.id}")

    def _spawn_task(self, coro, what: str):
        """create_task that keeps a reference and logs a failure instead of
        leaving it as 'Task exception was never retrieved' at shutdown."""
        task = asyncio.create_task(coro)
        self._tasks.add(task)

        def done(t: asyncio.Task):
            self._tasks.discard(t)
            if not t.cancelled() and t.exception() is not None:
                log.error("%s failed", what, exc_info=t.exception())
        task.add_done_callback(done)

    def _on_exit(self, job: Job, exit_code: int | None):
        oom_before = self._oom_at_start.pop(job.id, None)
        # read (and reset) the capped scope of a scoped job once, whatever the outcome
        scope = runner.scope_result(job.id) if runner.scoped(job.spec) and exit_code is not None else None
        if job.end_state is None:
            if exit_code == 0:
                self.db.update_job(job.id, end_state=SUCCEEDED, exit_code=0,
                                   cause=models.CAUSE_OK)
            elif exit_code is not None:
                cause, error = self._exit_cause(job, exit_code, oom_before, scope)
                self.db.update_job(job.id, end_state=FAILED, exit_code=exit_code,
                                   error=error, cause=cause)
            else:
                # Re-attached job vanished while we were away: status unknowable.
                # Favour success (the job ran its course); the event notes it.
                self.db.update_job(job.id, end_state=SUCCEEDED,
                                   cause=models.CAUSE_UNKNOWN)
        msg = f"process exited (code {exit_code})" if exit_code is not None \
            else "process gone; re-attached supervision ended"
        self._to_reclaim(job, msg)

    @staticmethod
    def _exit_cause(job: Job, exit_code: int, oom_before: int | None,
                    scope: str | None = None) -> tuple[str, str]:
        """Classify a non-zero exit the daemon did not cause (no cancel/timeout)."""
        if scope == "oom-kill":  # something in the job's scope hit its --mem cap
            return models.CAUSE_OOM, (f"exit code {exit_code}: over --mem "
                                      f"{job.spec.mem_gb or config.DEFAULT_CPU_MEM_GB:g} GB, OOM killed")
        sig = signal_of(exit_code)
        if sig is None:
            return models.CAUSE_EXIT, f"exit code {exit_code}"
        if job.spec.room == "gpu" and sig == "SIGKILL" and oom_before is not None:
            after = runner.oom_kill_count()
            if after is not None and after > oom_before:
                return models.CAUSE_OOM, f"exit code {exit_code}: OOM killed"
        return models.CAUSE_SIGNAL, f"exit code {exit_code}: {sig}, not sent by the daemon"

    def _to_reclaim(self, job: Job, msg: str):
        if job.state != RUNNING:
            return
        self._procs.pop(job.id, None)
        self._reattached.discard(job.id)
        self._reclaim_since[job.id] = time.monotonic()
        transition(self.db, job.id, RECLAIMING, msg=msg)
        self._wake.set()  # reclaim (and the admission behind it) on the next tick, not tick_s later

    def _kill_stragglers(self, job: Job) -> bool:
        """SIGTERM what the job left behind (anything still tagged with its id,
        e.g. a server it started under setsid), SIGKILL after a grace. True
        while reclaim should wait for them; after the SIGKILL it returns False
        and the normal reclaim (VRAM check, timeout) takes over, so a process
        stuck in the kernel cannot hold the queue forever."""
        first = self._stragglers_termed.get(job.id)
        if first is None:
            pids = procs.signal_job(job.id, signal.SIGTERM)
            if not pids:
                return False
            self._stragglers_termed[job.id] = time.monotonic()
            self.db.add_event(job.id, RECLAIMING, f"SIGTERM to {len(pids)} process(es) the job left running: {pids}")
            return True
        if time.monotonic() - first < config.STRAGGLER_GRACE_S:
            return bool(procs.job_pids(job.id))
        if job.id not in self._stragglers_killed:
            self._stragglers_killed.add(job.id)
            pids = procs.signal_job(job.id, signal.SIGKILL)
            if pids:
                self.db.add_event(job.id, RECLAIMING, f"SIGKILL to {len(pids)} process(es) still alive after SIGTERM: {pids}")
        return False

    def _step_reclaim(self, job: Job):
        if self._kill_stragglers(job):
            return  # wait for them to exit before judging VRAM or finalizing
        if job.spec.room == "cpu" and job.end_state is not None:
            self._finalize(job)  # no VRAM to wait for
            return
        if any(a.state == RUNNING for a in self._active(job.spec.room)):
            self._finalize(job)  # others still hold the card; nothing to compare
            return
        if job.end_state is None:
            self._force_terminal(job, FAILED, "daemon restart during reclaim",
                                 models.CAUSE_DAEMON_RESTART)
            return
        elapsed = time.monotonic() - self._reclaim_since.get(job.id, time.monotonic())
        if self._reclaim_ready(job):
            self._finalize(job)
        elif elapsed > self.reclaim_timeout_s:
            info = self._reclaim_info.get(job.id, {})
            detail = (f"leftover kfd pids {info.get('leftovers', [])}, "
                     f"vram_delta {info.get('vram_delta_gb')} GB")
            if self.strict_reclaim:
                if job.id not in self._reclaim_warned:
                    self._reclaim_warned.add(job.id)
                    self.db.add_event(job.id, RECLAIMING,
                                      f"reclaim hold active (--strict-reclaim); {detail}")
                return
            if job.id not in self._reclaim_warned:
                self._reclaim_warned.add(job.id)
                self.db.add_event(job.id, RECLAIMING,
                                  f"reclaim timeout; proceeding; {detail}")
            self._finalize(job)

    # ---- telemetry (Phase 2)

    def _maybe_sample(self):
        if not self._telemetry_enabled:
            return
        mono = time.monotonic()
        if (self._last_sample_time is not None
                and mono - self._last_sample_time < self.sample_interval_s):
            return
        self._last_sample_time = mono
        sample = self._sampler.sample()
        self._latest_sample = sample
        used = sample.get("vram_used")
        if used is None:
            return
        temp_milli, power = sample.get("temp_milli"), sample.get("power_watts")
        self._ring.append({"ts": time.time(), "used": used, "busy": sample.get("busy_percent"),
                           "temp_c": round(temp_milli / 1000, 1) if temp_milli is not None else None,
            "junction_c": (round(sample["junction_milli"] / 1000, 1) if sample.get("junction_milli") is not None
                           else None),
            "mem_temp_c": (round(sample["mem_temp_milli"] / 1000, 1) if sample.get("mem_temp_milli") is not None
                           else None),
                           "power_w": round(power, 1) if power is not None else None})

        active = bool(self._active("gpu"))
        if (self._idle_since is not None and self._baseline_bytes is not None
                and not self._collecting_baseline
                and mono - self._idle_since >= config.IDLE_REMEASURE_S):
            self._collecting_baseline = True
            self._baseline_samples = []
            self._idle_since = mono
        if not active and self._collecting_baseline:
            self._baseline_samples.append(used)
            if len(self._baseline_samples) >= 10:
                self._baseline_bytes = telemetry.median(self._baseline_samples)
                self._kfd_baseline = telemetry.kfd_holder_pids()
                self._outside_base = self._outside_vram()
                self._collecting_baseline = False
                self._baseline_samples = []

        baseline = self._baseline_bytes if self._baseline_bytes is not None else used
        busy = sample.get("busy_percent")
        running = [j for j in self._active("gpu") if j.state == RUNNING]
        for job in running:
            if job.kind == "job":
                # card-wide growth is this job's only while it runs alone; beside others (a
                # resident LLM) it would book their VRAM as its peak, and predict_peak would then
                # keep it from ever joining them again: use its own processes' fdinfo VRAM
                delta = (max(0, used - baseline) if len(running) == 1
                         else self._fd_vram.get(job.id, 0))
                self._peaks[job.id] = max(self._peaks.get(job.id, 0), delta)
            if busy is not None:
                self._account_busy(job.id, busy, mono)
                if busy < self.low_use_busy_pct:
                    self._low_since.setdefault(job.id, mono)
                else:
                    self._low_since.pop(job.id, None)

    def _account_busy(self, job_id: str, busy: int, mono: float):
        """Per running job: busy % sum and time held below IDLE_BUSY_PCT.
        Concurrent shared jobs each see the whole card's busy %."""
        u = self._usage.setdefault(job_id, {"busy_sum": 0.0, "n": 0, "idle_s": 0.0,
                                            "idle_since": None, "last": None})
        u["busy_sum"] += busy
        u["n"] += 1
        idle = busy < config.IDLE_BUSY_PCT
        if idle and u["last"] is not None:
            u["idle_s"] += mono - u["last"]
        if not idle:
            u["idle_since"] = None
        elif u["idle_since"] is None:
            u["idle_since"] = mono
        u["last"] = mono

    def _thermal_hold_active(self) -> bool:
        if not self._telemetry_enabled or not self._latest_sample:
            return False
        temp_milli = self._latest_sample.get("temp_milli")
        if temp_milli is None:
            return False
        threshold_c = (self.thermal_max_c if self.thermal_max_c is not None
                       else config.THERMAL_MAX_MILLI / 1000)
        return temp_milli >= threshold_c * 1000

    def _reclaim_ready(self, job: Job) -> bool:
        """VRAM hygiene: sampled vram back at baseline and no leftover kfd holders."""
        if not self._telemetry_enabled or self._baseline_bytes is None:
            return True
        sample = self._sampler.sample()
        used = sample.get("vram_used")
        if used is None:
            return True
        vram_ok = used <= self._baseline_bytes + config.RECLAIM_SLACK_BYTES
        holders = telemetry.kfd_holder_pids()
        leftovers = holders - self._kfd_baseline
        ready = vram_ok and not leftovers
        if not ready:
            # a GPU program started outside the queue while the job ran (a desktop app, a tool
            # launched by hand) is not the job's leftover: waiting for it only burned the whole
            # reclaim timeout before every next admission
            outside = {p for p in leftovers if self._outside(p)}
            grown = max(0, self._outside_vram() - self._outside_base)
            leftovers -= outside
            vram_ok = used <= self._baseline_bytes + config.RECLAIM_SLACK_BYTES + grown
            ready = vram_ok and not leftovers
            if ready:
                self.db.add_event(job.id, RECLAIMING,
                                  f"GPU use outside the queue ignored: pids {sorted(outside)}, "
                                  f"{grown / 1024**3:.2f} GB")
        if ready:
            self._reclaim_info.pop(job.id, None)
        else:
            self._reclaim_info[job.id] = {
                "leftovers": sorted(leftovers),
                "vram_delta_gb": round(max(0, used - self._baseline_bytes) / 1024**3, 3),
            }
        return ready

    def _outside(self, pid: int) -> bool:
        """True for a process that provably is not a job's: no job tag, and a cgroup that is
        neither the daemon's (unscoped jobs live there) nor a job scope. Unknown = not outside."""
        d = cpu.cgroup_dir(pid)
        if d is None or d == self._own_cgroup or d.name.startswith("gwr-"):
            return False
        return procs.job_of(pid) is None

    def _outside_vram(self) -> int:
        """Bytes of VRAM held by processes outside the queue (DRM fdinfo)."""
        return sum(pr.vram_kib * 1024 for pr in procs.scan(pdev=self._pdev, fd_cache=self._gpu_fd_cache)
                   if pr.job_id is None and self._outside(pr.pid))

    def _requeue(self, job: Job):
        """A preempted job's process is gone and the card reclaimed: same row, same spec, back to waiting. Its
        owner's `wait` and log stream stay open; submitted_at restarts so it does not out-age the waiter it
        yielded to."""
        for d in (self._peaks, self._cpu_usage, self._usage, self._low_since, self._cpu_notified,
                  self._reclaim_since, self._reclaim_info, self._wall_guess, self._stragglers_termed,
                  self._paused_at, self._paused_s, self._oom_at_start):
            d.pop(job.id, None)
        for s in (self._reclaim_warned, self._thermal_notified, self._stragglers_killed, self._deadline_notified):
            s.discard(job.id)
        n = (job.preemptions or 0) + 1
        wall = time.time() - job.started_at if job.started_at else 0.0
        self.db.update_job(job.id, state=WAITING, submitted_at=time.time(), started_at=None, ended_at=None,
                           pid=None, pgid=None, exit_code=None, error=None, end_state=None, cause=None,
                           wall_s=None, preemptions=n)
        self.db.add_event(job.id, WAITING, f"requeued after {wall:.0f}s run (preemption {n}); same spec")
        log.info("job %s requeued (preemption %d)", job.id, n)

    def _finalize(self, job: Job):
        if job.end_state == WAITING:
            return self._requeue(job)
        end = job.end_state or FAILED
        now = time.time()
        wall = (now - job.started_at) if job.started_at else None
        if job.id in self._peaks:
            peak_gb = round(self._peaks.pop(job.id) / 1024**3, 3)
            self.db.update_job(job.id, peak_vram_gb=peak_gb)
        cu = self._cpu_usage.pop(job.id, None)
        if cu is not None:
            self.db.update_job(job.id, cpu_s=round(cu["cpu_s"], 1),
                               peak_rss_gb=round(cu["peak_rss"] / 1024**3, 3),
                               energy_wh=round(cu["energy_j"] / 3600, 3))
        self._cpu_notified.pop(job.id, None)
        usage = self._usage.pop(job.id, None)
        if usage is not None and usage["n"]:
            self.db.update_job(job.id, mean_busy_pct=round(usage["busy_sum"] / usage["n"], 1),
                               idle_s=round(usage["idle_s"], 1))
        self.db.update_job(job.id, state=end, ended_at=now, wall_s=wall)
        self._reclaim_since.pop(job.id, None)
        self._reclaim_warned.discard(job.id)
        self._reclaim_info.pop(job.id, None)
        self._thermal_notified.discard(job.id)
        self.db.add_event(job.id, end,
                          f"finalized; wall {wall:.1f}s" if wall else "finalized")
        self._write_result(job.id, end)
        self._terminal_event(job.id).set()
        log.info("job %s %s", job.id, end)
        self._after_terminal(job.id, end)
        self._forget(job.id)

    # ---- admission

    def _admit(self, now: float):
        self._admit_gpu(now)
        self._admit_cpu(now)

    def _active(self, room: str) -> list[Job]:
        return [j for j in self.db.active_jobs() if j.spec.room == room]

    def _waiting(self, room: str) -> list[Job]:
        return [j for j in self.db.list_jobs(state=WAITING)
                if j.spec.room == room and j.id not in self._deferred and not self._dep_blocked(j)]

    def _admit_gpu(self, now: float):
        active = self._active("gpu")
        waiting = self._waiting("gpu")
        boosts = self._boosts(now)
        if active:
            if self._try_preempt(active, waiting, now, boosts):
                return
            job = self._backfill(waiting, active, now, boosts)
            if job is None:
                if not self._preempt_for_waiter(active, waiting, now, boosts):
                    self._downgrade_low_use(active, waiting)
                return
        else:
            job = pick_next(waiting, now, boosts)
        if job is None:
            if self._idle_since is None:
                self._idle_since = time.monotonic()
            self._after_idle(now)
            return
        if self._thermal_hold_active():
            if job.id not in self._thermal_notified:
                self._thermal_notified.add(job.id)
                temp_c = round(self._latest_sample["temp_milli"] / 1000, 1)
                self.db.add_event(job.id, WAITING, f"thermal hold: {temp_c}C")
            return
        self._thermal_notified.discard(job.id)
        if job.spec.mem_gb is not None and self._ram_wait(job):
            return
        if self._idle_since is not None and self.on_idle_cmd:
            subprocess.Popen(self.on_idle_cmd, shell=True, start_new_session=True)
            log.info("on-idle refill hook fired: %s", self.on_idle_cmd)
        self._idle_since = None
        self._idle_fired = False
        self._start_job(job)

    # ---- cpu room: declared threads and RAM against a budget

    def _cpu_declared(self, spec: JobSpec) -> tuple[float, float]:
        return (spec.cores or config.DEFAULT_CPU_CORES, spec.mem_gb or config.DEFAULT_CPU_MEM_GB)

    def _cpu_budget(self) -> tuple[float, float]:
        ncpu = self._cpu.ncpu if self._cpu else (os.cpu_count() or 1)
        total = (self._cpu_latest.get("mem_total") or 0) / 1024**3
        if not total:
            total = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 1024**3
        return (max(1.0, ncpu - self.cpu_reserve_threads),
                max(1.0, round(total - self.cpu_reserve_gb, 1)))

    def _admit_cpu(self, now: float):
        """Head of line only: a big job is never starved by smaller ones behind it."""
        job = pick_next(self._waiting("cpu"), now, self._boosts(now))
        if job is None:
            return
        cores, mem = self._cpu_declared(job.spec)
        running = self._active("cpu")
        used_cores = sum(self._cpu_declared(j.spec)[0] for j in running)
        used_mem = sum(self._cpu_declared(j.spec)[1] for j in running)
        b_cores, b_mem = self._cpu_budget()
        why = None
        timed = [j for j in self._active("gpu") if j.spec.timed]
        if timed:
            why = f"waiting for timed gpu job: {timed[0].id}"
        elif used_cores + cores > b_cores:
            why = f"waiting for threads: {used_cores:g} of {b_cores:g} declared"
        elif used_mem + mem > b_mem:
            why = f"waiting for RAM: {used_mem:g} of {b_mem:g} GB declared"
        if why:
            self._tell_waiting(job, why)
            return
        if self._ram_wait(job):
            return
        self._cpu_notified.pop(job.id, None)
        self._start_job(job)

    def _tell_waiting(self, job: Job, why: str):
        """One WAITING event per reason kind (text before the colon)."""
        kind = why.split(":")[0]
        if self._cpu_notified.get(job.id) != kind:
            self._cpu_notified[job.id] = kind
            self.db.add_event(job.id, WAITING, why)

    def _declared_ram(self, job: Job) -> float | None:
        """GB of RAM a job declared: --mem, the cpu room's default, None for an undeclared gpu job."""
        return self._cpu_declared(job.spec)[1] if job.spec.room == "cpu" else job.spec.mem_gb

    def _ram_free_bytes(self) -> int | None:
        """MemAvailable minus what running jobs declared but do not use yet: a
        job declared at 40 GB and at 10 GB so far will still take 30 GB."""
        avail = self._cpu_latest.get("mem_available")
        if avail is None:
            return None
        for j in self.db.active_jobs():
            gb = self._declared_ram(j)
            if j.state == RUNNING and gb is not None:
                used = (self._cpu_usage.get(j.id) or {}).get("rss_now", 0)
                avail -= max(0, int(gb * 1024**3) - used)
        return avail

    def _ram_wait(self, job: Job) -> bool:
        """True (and one event) while free RAM cannot hold the job's --mem plus headroom."""
        free = self._ram_free_bytes()
        mem = self._declared_ram(job)
        if free is None or mem is None or free / 1024**3 >= mem + config.MEM_HEADROOM_GB:
            return False
        self._tell_waiting(job, f"waiting for RAM: {free / 1024**3:.1f} GB free, "
                                f"declares {mem:g} GB + {config.MEM_HEADROOM_GB:g} headroom")
        return True

    def _maybe_sample_cpu(self):
        mono = time.monotonic()
        if self._cpu is None or (self._cpu_last_sample is not None
                                 and mono - self._cpu_last_sample < self.sample_interval_s):
            return
        dt = mono - self._cpu_last_sample if self._cpu_last_sample is not None else None
        self._cpu_last_sample = mono
        self._cpu_latest = s = self._cpu.sample()
        groups, self._cpu_rows = self._cpu.processes()
        self._cpu_ring.append({"ts": time.time(), "busy": s.get("busy_percent"),
                               "temp_c": s.get("tctl_c"), "power_w": s.get("power_w"),
                               "mem_used": (s["mem_total"] - s["mem_available"])
                               if s.get("mem_total") and s.get("mem_available") else None})
        busy_cores = (s.get("busy_percent") or 0) / 100 * self._cpu.ncpu
        pids: dict[str, list[int]] = {}
        for job in self.db.active_jobs():
            if job.state != RUNNING or job.kind != "job" or not job.pgid:
                continue
            u = self._cpu_usage.setdefault(job.id, {"cpu_s": 0.0, "peak_rss": 0, "energy_j": 0.0})
            cores = self._job_cpu(job, u, groups, dt)
            u["cores_now"] = round(cores, 2)
            if dt and s.get("power_w") and busy_cores > 0:
                u["energy_j"] += s["power_w"] * min(1.0, cores / busy_cores) * dt
            pids[job.id] = (cpu.cgroup_pids(u["cgroup"]) if u.get("cgroup")
                            else [r["pid"] for r in self._cpu_rows if r["pgrp"] == job.pgid])
        self._maybe_sample_pss(pids, mono)

    def _maybe_sample_pss(self, pids: dict[str, list[int]], mono: float):
        """PSS per running job, off the tick thread: smaps_rollup of a 46 GB
        ComfyUI would block the 500 ms tick for about 0.4 s."""
        self._pss = {k: v for k, v in self._pss.items() if k in pids}
        if not pids or self._pss_busy or (self._pss_last is not None
                                          and mono - self._pss_last < config.PSS_INTERVAL_S):
            return
        self._pss_last, self._pss_busy = mono, True
        root = self._cpu.proc_root

        def work():
            return {j: cpu.pss_bytes(p, root) for j, p in pids.items()}

        async def run():
            try:
                self._pss.update(await asyncio.to_thread(work))
            finally:
                self._pss_busy = False
        self._spawn_task(run(), "pss sample")

    def _job_cpu(self, job: Job, u: dict, groups: dict, dt: float | None) -> float:
        """Threads busy now; updates cpu_s, rss_now and peak_rss. A scoped job is
        read from its scope's cgroup (every descendant, whatever its process
        group); an unscoped gpu job from its process group (it shares the
        daemon's cgroup)."""
        if runner.scoped(job.spec):
            if "cgroup" not in u:
                u["cgroup"] = cpu.cgroup_dir(job.pid) if job.pid else None
            usage = cpu.cgroup_usage(u["cgroup"]) if u["cgroup"] else None
            if usage is not None:
                prev = u["cpu_s"]
                u["cpu_s"], u["peak_rss"], u["rss_now"] = usage[0], max(u["peak_rss"], usage[1]), usage[2]
                return (usage[0] - prev) / dt if dt and prev else 0.0
        g = groups.get(job.pgid, {"cores": 0.0, "rss": 0})
        u["rss_now"] = g["rss"]
        u["peak_rss"] = max(u["peak_rss"], g["rss"])
        if dt:
            u["cpu_s"] += g["cores"] * dt
        return g["cores"]

    # ---- shared admission (one rule for residents, leases and concurrency)

    def _backfill(self, waiting: list[Job], active: list[Job], now: float,
                  boosts: dict[str, int]) -> Job | None:
        """Mini-rooms: walk the queue best first and take the first job that fits
        beside the running shared jobs. At the first exclusive job that does not
        fit, the card drains for it; behind it only a shared job whose own
        --timeout ends before every running job's does may still start (EASY
        backfill: it cannot delay the exclusive job). A running job with no
        timeout means no drain end, so nothing jumps the exclusive job."""
        if len(active) >= config.MAX_ACTIVE_JOBS:  # co-run cap (config.MAX_ACTIVE_JOBS): no job joins a full card
            return None
        drain_end = None
        for job in rank(waiting, now, boosts):
            if self._small_joiner(job, active):  # bounded: it ends within SMALL_WALL_S, so a drain waits at most that
                return job
            if drain_end is not None:
                t = job.spec.timeout_s
                if job.spec.shared and t and now + t <= drain_end and self._fits_alongside(job, active):
                    return job
                continue
            if self._fits_alongside(job, active):
                return job
            if not job.spec.shared:
                ends = [a.started_at + a.spec.timeout_s for a in active if a.started_at and a.spec.timeout_s]
                if len(ends) < len(active):
                    return None
                drain_end = max(ends)
        return None

    def _small_joiner(self, job: Job, active: list[Job]) -> bool:
        """A short, small job may start beside any running job: predicted wall <= SMALL_WALL_S, declared VRAM <=
        SMALL_VRAM_GB, measured free VRAM >= its declaration + SMALL_MARGIN_GB (declarations of exclusive jobs are
        not trusted), no --timed job active (its timings stay clean). RAM is checked later by the --mem gate."""
        wall = self._wall_guess.get(job.id)
        if wall is None:
            fp = telemetry.fingerprint_of(job.spec.cmd) if job.spec.cmd else ""
            wall = (telemetry.predict_wall(self.db, fp) if fp else None) or job.spec.timeout_s
        if wall is None or wall > config.SMALL_WALL_S or job.kind != "job":
            return False
        if any(a.spec.timed or a.state != RUNNING for a in active):
            return False
        est = job.spec.estimated_vram_gb
        if est is None and job.spec.cmd:
            est, _ = telemetry.predict_peak(self.db, telemetry.fingerprint_of(job.spec.cmd))
        if est is None:  # the 2 GiB default is a packing guess; a joiner needs --vram or a measured peak
            return False
        need = int(est * 1024**3)
        if need > config.SMALL_VRAM_GB * 1024**3:
            return False
        s = self._latest_sample or {}
        used, total = s.get("vram_used"), s.get("vram_total")
        if used is None or total is None:
            return False
        return used + need + int(config.SMALL_MARGIN_GB * 1024**3) <= total

    def _declared_bytes(self, job: Job) -> int:
        est = job.spec.estimated_vram_gb
        if est is None and job.spec.cmd:
            est, _ = telemetry.predict_peak(self.db, telemetry.fingerprint_of(job.spec.cmd))
        if est is None:
            est = config.DEFAULT_DECLARED_GB
        return int(est * 1024**3)

    def _budget_bytes(self) -> int | None:
        total = self._latest_sample.get("vram_total") if self._latest_sample else None
        if total is None:
            return None
        return total - (self._baseline_bytes or 0) - config.RECLAIM_SLACK_BYTES

    @staticmethod
    def _resident(job: Job) -> bool:
        """Long-lived co-tenant (lease, or shared job with no --timeout or one over RESIDENT_MIN_S)."""
        t = job.spec.timeout_s
        return job.kind == "lease" or t is None or t > config.RESIDENT_MIN_S

    def _fits_alongside(self, job: Job, active: list[Job]) -> bool:
        """Any job joins running *shared* jobs when declared VRAM fits the budget.

        `shared` means "others may run alongside me"; a non-shared job can still
        join residents (not transient shared jobs: its timings stay clean), but
        nothing joins it while it runs.
        """
        if not all(a.spec.shared and a.state == RUNNING for a in active):
            return False
        if not job.spec.shared and not all(self._resident(a) for a in active):
            return False  # exclusive (timing) runs join residents only, never transient shared batch jobs
        budget = self._budget_bytes()
        if budget is None:
            return False
        return self._declared_bytes(job) + sum(self._declared_bytes(a) for a in active) <= budget

    def _admits_after(self, job: Job, rest: list[Job]) -> bool:
        """Could `job` start if only `rest` kept running?"""
        return len(rest) < config.MAX_ACTIVE_JOBS and (not rest or self._fits_alongside(job, rest))

    def _preempt_for_waiter(self, active: list[Job], waiting: list[Job], now: float,
                            boosts: dict[str, int]) -> bool:
        """Kill-and-requeue: a waiter that waited over preempt_wait_s may stop running --preemptible jobs.

        Qualifies: any exclusive (non-shared) waiter, or a shared waiter whose base priority is above the victim's
        (aging does not count: equal-priority shared jobs would otherwise take turns throwing work away). Needs the stop to let the waiter start (the rest must admit it). The victim is SIGTERMed (grace, then
        SIGKILL on its group), marked preempted and put back to waiting with the same spec, so its owner's `wait`
        keeps blocking and it resumes later. Pinned (timed/exclusive) jobs, jobs preempted MAX_PREEMPTIONS times and
        SIGSTOPped ones and jobs started under preempt_min_run_s ago are never victims. Returns True when a stop was started."""
        if (any(a.state != RUNNING or a.end_state is not None for a in active)
                or self._thermal_hold_active()):
            return False
        pool = [a for a in active if a.kind == "job" and a.spec.preemptible and not a.spec.pinned()
                and a.id not in self._preempted and (a.preemptions or 0) < config.MAX_PREEMPTIONS
                and now - (a.started_at or now) >= self.preempt_min_run_s]
        if not pool:
            return False
        for w in rank(waiting, now, boosts):
            if now - w.submitted_at < self.preempt_wait_s:
                continue
            cands = sorted((v for v in pool if not w.spec.shared or v.priority < w.priority),
                           key=lambda v: (v.priority, -(v.started_at or 0)))
            chosen: list[Job] = []
            for v in cands:
                chosen.append(v)
                ids = {c.id for c in chosen}
                if self._admits_after(w, [a for a in active if a.id not in ids]):
                    self._owed.add(w.id)
                    for victim in chosen:
                        self._preempt_kill(victim, w, now)
                    return True
        return False

    def _preempt_kill(self, victim: Job, waiter: Job, now: float):
        # end_state first: the supervisor honours it on exit and _finalize requeues instead of ending the job
        self.db.update_job(victim.id, end_state=WAITING, cause=models.CAUSE_PREEMPTED)
        self.db.add_event(victim.id, RUNNING,
                          f"preempted by {waiter.id} (waited {now - waiter.submitted_at:.0f}s): SIGTERM, "
                          f"SIGKILL after the grace; requeued once it exits")
        log.info("job %s preempted for %s", victim.id, waiter.id)
        self._spawn_task(self._kill(victim), f"preempt kill of {victim.id}")

    def _downgrade_low_use(self, active: list[Job], waiting: list[Job]):
        """An exclusive job under low_use_busy_pct % GPU busy for low_use_s while others wait becomes shared,
        so shared jobs that fit in free VRAM can co-run. Timed/exclusive-marked jobs are never touched. Its declared
        VRAM is raised to the measured peak first: joiners pack on that number."""
        if not waiting:
            return
        mono = time.monotonic()
        for a in active:
            since = self._low_since.get(a.id)
            if (a.state != RUNNING or a.kind != "job" or a.spec.shared or a.spec.pinned()
                    or a.end_state is not None or since is None or mono - since < self.low_use_s):
                continue
            spec = JobSpec.from_dict(a.spec.to_dict())
            spec.shared = True
            self._declare_measured(a, spec)
            self.db.update_spec(a.id, spec)
            self.db.add_event(a.id, RUNNING,
                              f"downgraded to shared: GPU busy under {self.low_use_busy_pct:g}% for "
                              f"{mono - since:.0f}s while {len(waiting)} job(s) wait; declares "
                              f"{spec.estimated_vram_gb:g} GB")

    def _try_preempt(self, active: list[Job], waiting: list[Job], now: float,
                      boosts: dict[str, int]) -> bool:
        """Preempt the sole running preemptible job for a priority>=90 arrival.

        Only when both jobs' declared VRAM fits the card at once -- the
        preempted process keeps its allocation while stopped.
        """
        if len(active) != 1:
            return False
        running_job = active[0]
        if (running_job.state != RUNNING or running_job.kind != "job"
                or not running_job.spec.preemptible):
            return False
        incoming = pick_next(waiting, now, boosts)
        if incoming is None or incoming.priority < 90:
            return False
        r_est = running_job.spec.estimated_vram_gb
        i_est = incoming.spec.estimated_vram_gb
        total = self._latest_sample.get("vram_total") if self._latest_sample else None
        if r_est is None or i_est is None or total is None:
            return False
        if (r_est + i_est) * 1024**3 > total:
            return False
        if running_job.pgid:
            try:
                os.killpg(running_job.pgid, signal.SIGSTOP)
            except ProcessLookupError:
                return False
        self._preempted.append(running_job.id)
        self._paused_at[running_job.id] = time.time()
        self.db.add_event(running_job.id, RUNNING,
                          f"preempted by {incoming.id} (priority {incoming.priority})")
        self._start_job(incoming)
        return True

    def _start_job(self, job: Job):
        now = time.time()
        run_dir = self.runs_dir / job.id
        try:
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / "spec.json").write_text(json.dumps(job.spec.to_dict(), indent=2))
        except OSError as exc:
            self._force_terminal(job, FAILED, f"cannot create run dir: {exc}",
                                 models.CAUSE_SPAWN_FAILED)
            return
        self.db.update_job(job.id, run_dir=str(run_dir))
        self._ensure_started(job.id).set()
        if job.spec.room == "gpu" and self._sampler is not None:
            caps = self._sampler.caps()
            self.db.update_job(job.id, **caps)
            (run_dir / "caps.json").write_text(json.dumps(caps))
        transition(self.db, job.id, STARTING, msg="admitted")
        if job.kind == "lease":
            self.db.update_job(job.id, started_at=now)
            transition(self.db, job.id, RUNNING, msg="lease granted")
            self._cois_heartbeat(job)
            return
        fp = telemetry.fingerprint_of(job.spec.cmd) if job.spec.cmd else ""
        estimate = job.spec.estimated_vram_gb
        if estimate is None and fp:
            predicted, n = telemetry.predict_peak(self.db, fp)
            if predicted is not None:
                estimate = predicted
                self.db.add_event(job.id, STARTING,
                                  f"estimated {predicted:.3f} GB from history ({n} runs)")
        if estimate is not None and self._latest_sample:
            vram_used = self._latest_sample.get("vram_used")
            vram_total = self._latest_sample.get("vram_total")
            if (vram_used is not None and vram_total is not None
                    and vram_used + estimate * 1024**3 > vram_total):
                self.db.add_event(job.id, STARTING, "admitted_with_deficit")
        self._oom_at_start[job.id] = runner.oom_kill_count()
        try:
            proc = runner.launch(job.spec, job.id, run_dir)
        except Exception as exc:
            self._oom_at_start.pop(job.id, None)
            transition(self.db, job.id, FAILED, error=f"spawn failed: {exc}",
                       msg=f"spawn failed: {exc}", cause=models.CAUSE_SPAWN_FAILED,
                       ended_at=time.time())
            self._terminal_event(job.id).set()
            self._after_terminal(job.id, FAILED)
            self._forget(job.id)
            return
        self._procs[job.id] = proc
        self._watch_exit(proc.pid)
        update = {"pid": proc.pid, "pgid": proc.pid, "started_at": now}
        if fp:
            update["fingerprint"] = fp
        self.db.update_job(job.id, **update)
        transition(self.db, job.id, RUNNING, msg=f"spawned pid {proc.pid}")
        self._cois_heartbeat(job)

    # ---- seams filled by later phases

    def _boosts(self, now: float) -> dict[str, int]:
        boosts: dict[str, int] = {}
        for job in self.db.list_jobs(state=WAITING):
            deadline = job.spec.deadline
            if deadline is None:
                continue
            fp = telemetry.fingerprint_of(job.spec.cmd) if job.spec.cmd else ""
            wall = (telemetry.predict_wall(self.db, fp) if fp else None) or 0.0
            if deadline - now <= wall:
                boosts[job.id] = 10_000
                if job.id not in self._deadline_notified:
                    self._deadline_notified.add(job.id)
                    self.db.add_event(
                        job.id, WAITING,
                        f"deadline escalation: {deadline - now:.0f}s left, "
                        f"predicted wall {wall:.0f}s")
            else:
                self._deadline_notified.discard(job.id)
        for job in self.db.list_jobs(state=WAITING):  # short jobs first
            if job.id not in self._wall_guess:
                fp = telemetry.fingerprint_of(job.spec.cmd) if job.spec.cmd else ""
                self._wall_guess[job.id] = (telemetry.predict_wall(self.db, fp) if fp else None) or job.spec.timeout_s
            pts = small_bonus(self._wall_guess[job.id])
            if pts:
                boosts[job.id] = boosts.get(job.id, 0) + pts
            if job.id in self._owed:  # a preemption was made for it: the freed slot is its, not the victim's
                boosts[job.id] = boosts.get(job.id, 0) + 10_000
        self._owed &= {j.id for j in self.db.list_jobs(state=WAITING)}
        return boosts

    def _dep_blocked(self, job: Job) -> bool:
        parent_id = job.spec.after
        if not parent_id:
            return False
        parent = self.db.get_job(parent_id)
        if parent is None or parent.state not in TERMINAL:
            if job.id not in self._dep_notified:
                self._dep_notified.add(job.id)
                self.db.add_event(job.id, WAITING,
                                  f"blocked on dependency {parent_id}")
            return True
        if job.spec.after_success and parent.state != SUCCEEDED:
            self._force_terminal(job, FAILED, "dependency failed", models.CAUSE_DEPENDENCY)
            self._after_terminal(job.id, FAILED)
            return True
        self._dep_notified.discard(job.id)
        return False

    def _after_idle(self, now: float):
        if self.on_idle_cmd and not self._idle_fired:
            self._idle_fired = True
            subprocess.Popen(self.on_idle_cmd, shell=True, start_new_session=True)
            log.info("on-idle hook fired: %s", self.on_idle_cmd)

    def _after_tick(self, now: float):
        self._cancel_orphans()
        self._check_alerts(now)
        self._maybe_write_state(now)

    def _cancel_orphans(self):
        """`gpu-wait run` owns its job and cancels it when it exits, but a
        SIGKILLed or crashed client cannot: the daemon cancels for it."""
        mono = time.monotonic()
        if self._orphan_last is not None and mono - self._orphan_last < self.alert_cfg["owner_check_s"]:
            return
        self._orphan_last = mono
        for j in self.db.active_jobs():
            gone = _run_client_gone(j) if j.state in (WAITING, STARTING, RUNNING) and j.end_state is None else None
            if gone:
                self._spawn_task(self.op_cancel({"job_id": j.id, "client": f"gpu-waitd: its {gone}"}),
                                 f"orphan cancel of {j.id}")

    # ---- alerts: forgotten jobs and system RAM (alerts.py)

    def _check_alerts(self, now: float):
        mono = time.monotonic()
        if self._alert_last is not None and mono - self._alert_last < self.sample_interval_s:
            return
        self._alert_last = mono
        running = [j for j in self.db.active_jobs() if j.state == RUNNING]
        if self._owner_last is None or mono - self._owner_last >= self.alert_cfg["owner_check_s"]:
            self._owner_last = mono
            panes = _herdr_panes() if any((j.spec.origin.get("herdr") or {}).get("pane_id")
                                          for j in running) else None
            self._owner_gone = {j.id: _owner_gone(j, panes) for j in running}
        snap = [{"id": j.id, "title": _describe(j)["title"], "room": j.spec.room,
                 "elapsed_s": now - j.started_at - self._paused(j.id, now) if j.started_at else None,
                 "timeout_s": j.spec.timeout_s, "idle_streak_s": self._usage_payload(j)["idle_streak_s"],
                 "rss_gb": self._cpu_payload(j)["rss_gb"], "owner_gone": self._owner_gone.get(j.id)}
                for j in running]
        for a in self._alerter.update(alerts.evaluate(snap, self._memory_payload(), self.alert_cfg), now):
            if a.job_id:
                self.db.add_event(a.job_id, RUNNING, f"alert: {a.title}: {a.body}")

    # ---- state.json for the plasmoid (Phase 6)

    def _maybe_write_state(self, now: float):
        if self.state_path is None:
            return
        if now - self._last_state_write < config.STATE_WRITE_S:
            return
        self._last_state_write = now
        try:
            payload = self._state_payload(now)
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload))
            os.replace(tmp, self.state_path)
        except Exception:
            log.exception("state.json write failed")

    def _state_payload(self, now: float) -> dict:
        gpu = self.op_gpu({})
        telemetry_block = {k: gpu.get(k) for k in
                           ("vram_used", "vram_total", "busy_percent", "temp_c", "junction_c", "mem_temp_c", "power_w")}
        running_jobs, queue = self._room_cards("gpu", now)
        scanned = procs.scan(pdev=self._pdev, fd_cache=self._gpu_fd_cache)
        processes = [{"pid": pr.pid, "name": pr.comm, "vram_kib": pr.vram_kib, "gtt_kib": pr.gtt_kib,
                      "klass": pr.klass, "job_id": pr.job_id, "managed": pr.managed}
                     for pr in scanned]
        fd_vram: dict[str, int] = {}
        for pr in scanned:
            if pr.job_id:
                fd_vram[pr.job_id] = fd_vram.get(pr.job_id, 0) + pr.vram_kib * 1024
        self._fd_vram = fd_vram
        idle_holders = [{"id": j.id, "cmd": " ".join(j.spec.cmd or []),
                         **self._usage_payload(j)}
                        for j in self._active("gpu")
                        if j.state == RUNNING and self._usage_payload(j)["idle_flag"]]
        cpu_block = self.op_cpu({})
        del cpu_block["ok"]
        job_pgids = {j.pgid: j.id for j in self.db.active_jobs() if j.pgid}
        top = sorted((r for r in self._cpu_rows if r["cores"] >= 0.05), key=lambda r: -r["cores"])[:12]
        cpu_block["processes"] = [{**r, "job_id": job_pgids.get(r["pgrp"]) or _scope_job(r["pid"])}
                                  for r in top]
        cpu_block["running_jobs"], cpu_block["queue"] = self._room_cards("cpu", now)
        return {"ts": now, "telemetry": telemetry_block, "idle_holders": idle_holders,
                "memory": gpu.get("memory"),
                "idle_flag_s": self.idle_flag_s, "ring": gpu.get("ring", []),
                "baseline_bytes": gpu.get("baseline_bytes"), "reclaim": gpu.get("reclaim"),
                "thermal_hold": gpu.get("thermal_hold", False), "hold": gpu.get("hold"),
                "budget_bytes": gpu.get("budget_bytes"), "declared_bytes": gpu.get("declared_bytes"),
                # `running` (first running job) stays for widgets installed before
                # running_jobs existed; they read it until plasmashell restarts
                "running": running_jobs[0] if running_jobs else None,
                "running_jobs": running_jobs, "queue": queue, "processes": processes,
                "cpu": cpu_block, "alerts": gpu.get("alerts", [])}

    def _room_cards(self, room: str, now: float) -> tuple[list[dict], list[dict]]:
        """(running cards, waiting cards in admission order) for one room."""
        running_jobs = []
        for j in self._active(room):
            if j.state != RUNNING:
                continue
            fp = telemetry.fingerprint_of(j.spec.cmd) if j.spec.cmd else ""
            wall = telemetry.predict_wall(self.db, fp) if fp else None
            elapsed = now - j.started_at if j.started_at else None
            running_jobs.append({
                **_card(j), "elapsed_s": elapsed, **self._usage_payload(j),
                "progress": self._progress(j, now), "cpu": self._cpu_payload(j),
                "predicted_remaining_s": (max(0.0, wall - elapsed)
                                          if wall is not None and elapsed is not None else None)})
        queue = []
        waiting = [j for j in self.db.list_jobs(state=WAITING) if j.spec.room == room]
        for j in _pick_order(waiting, now):
            fp = telemetry.fingerprint_of(j.spec.cmd) if j.spec.cmd else ""
            queue.append({**_card(j), "effective_priority": effective_priority(j, now),
                          "predicted_wall_s": telemetry.predict_wall(self.db, fp) if fp else None})
        return running_jobs, queue

    def _after_terminal(self, job_id: str, end_state: str):
        self._paused_at.pop(job_id, None)
        self._paused_s.pop(job_id, None)
        self._resume_preempted(time.monotonic())
        self._cois_complete(job_id)

    # ---- CoiOS Ring-2 hook (Phase 4)

    def _cois_heartbeat(self, job: Job):
        if job.spec.cois_task:
            self._cois_shell("heartbeat", job.spec.cois_task)

    def _cois_complete(self, job_id: str):
        job = self.db.get_job(job_id)
        if job is not None and job.spec.cois_task:
            self._cois_shell("complete", job.spec.cois_task)

    def _cois_shell(self, verb: str, task_id: str):
        try:
            subprocess.Popen(["cois", "task", verb, task_id],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            log.exception("cois task %s %s failed", verb, task_id)

    def _paused(self, job_id: str, now: float) -> float:
        """Seconds a job has spent SIGSTOPped by preemption, up to now."""
        at = self._paused_at.get(job_id)
        return self._paused_s.get(job_id, 0.0) + (now - at if at is not None else 0.0)

    def _resume_preempted(self, now: float):
        if not self._preempted:
            return
        active = self._active("gpu")
        if any(j.id not in self._preempted for j in active):
            return  # preemptor (or something else) still holds the slot
        job_id = self._preempted.pop(0)
        at = self._paused_at.pop(job_id, None)
        if at is not None:
            self._paused_s[job_id] = self._paused_s.get(job_id, 0.0) + time.time() - at
        job = self.db.get_job(job_id)
        if job is None:
            return
        if job.pgid:
            try:
                os.killpg(job.pgid, signal.SIGCONT)
            except ProcessLookupError:
                pass
        self.db.add_event(job.id, RUNNING, "resumed after preemptor ended")

    # ---- recovery

    def _recover(self):
        log.info("recovering jobs in flight")
        for job in self.db.active_jobs():
            if job.state == STARTING:
                self._force_terminal(job, FAILED, "daemon restart during start",
                                     models.CAUSE_DAEMON_RESTART)
            elif job.state == RUNNING:
                if job.kind == "lease":
                    self.db.add_event(job.id, RUNNING,
                                      "daemon restarted; lease retained")
                    continue
                if job.pid and runner.pid_alive(job.pid):
                    self._reattached.add(job.id)
                    self._watch_exit(job.pid)
                    self.db.add_event(job.id, RUNNING,
                                      f"daemon restarted; re-attached to pid {job.pid}")
                else:
                    self._force_terminal(job, FAILED, "daemon restart",
                                         models.CAUSE_DAEMON_RESTART)
            elif job.state == RECLAIMING:
                if job.end_state is None:
                    self._force_terminal(job, FAILED, "daemon restart during reclaim",
                                         models.CAUSE_DAEMON_RESTART)
                else:
                    self._reclaim_since[job.id] = time.monotonic()

    def _force_terminal(self, job: Job, end: str, msg: str, cause: str):
        self.db.update_job(job.id, state=end, ended_at=time.time(), error=msg, cause=cause)
        self.db.add_event(job.id, end, msg)
        self._terminal_event(job.id).set()
        self._forget(job.id)

    # ---- helpers

    async def _kill(self, job: Job):
        """Kill the process tree and reap. The supervisor transitions state."""
        if job.pgid:
            if job.id in self._preempted:
                # a SIGSTOPped group ignores SIGTERM until resumed
                self._preempted.remove(job.id)
                try:
                    os.killpg(job.pgid, signal.SIGCONT)
                except ProcessLookupError:
                    pass
            await asyncio.to_thread(runner.stop_group, job.pgid)
        proc = self._procs.get(job.id)
        if proc is not None:
            await asyncio.to_thread(proc.wait)

    def _result_path(self, job_id: str) -> Path:
        job = self.db.get_job(job_id)
        base = Path(job.run_dir) if job and job.run_dir else self.runs_dir / job_id
        return base / "result.json"

    def _write_result(self, job_id: str, end: str):
        job = self.db.get_job(job_id)
        result = {
            "job_id": job.id,
            "kind": job.kind,
            "state": end,
            "exit_code": job.exit_code,
            "error": job.error,
            "submitted_at": job.submitted_at,
            "started_at": job.started_at,
            "ended_at": job.ended_at,
            "wall_s": job.wall_s,
            "peak_vram_gb": job.peak_vram_gb,
            "pid": job.pid,
            "pgid": job.pgid,
            "run_dir": job.run_dir,
            "cmd": job.spec.cmd if job.kind == "job" else None,
            "cause": job.end_cause,
            "mean_busy_pct": job.mean_busy_pct,
            "idle_s": job.idle_s,
        }
        base = Path(job.run_dir) if job.run_dir else self.runs_dir / job.id
        try:
            base.mkdir(parents=True, exist_ok=True)
            (base / "result.json").write_text(json.dumps(result, indent=2))
        except OSError:
            log.exception("cannot write result.json for %s", job.id)

    def _ensure_terminal(self, job_id: str) -> asyncio.Event:
        if job_id not in self._terminal:
            self._terminal[job_id] = asyncio.Event()
        return self._terminal[job_id]

    def _terminal_event(self, job_id: str) -> asyncio.Event:
        return self._ensure_terminal(job_id)

    def _ensure_started(self, job_id: str) -> asyncio.Event:
        if job_id not in self._started:
            self._started[job_id] = asyncio.Event()
        return self._started[job_id]

    def _forget(self, job_id: str):
        """Drop a terminal job's in-memory state. Events were already set: their waiters hold
        them; a later `wait` reads the terminal row from the db."""
        ev = self._started.pop(job_id, None)
        if ev is not None:
            ev.set()  # a `logs --follow` still waiting for admission sees the end
        self._terminal.pop(job_id, None)
        for d in (self._peaks, self._usage, self._cpu_usage, self._paused_at, self._paused_s,
                  self._low_since, self._wall_guess, self._stragglers_termed, self._oom_at_start,
                  self._cpu_notified, self._owner_gone, self._fd_vram, self._pss, self._reclaim_since,
                  self._reclaim_info):
            d.pop(job_id, None)
        for st in (self._stragglers_killed, self._dep_notified, self._deadline_notified, self._deferred,
                   self._owed, self._thermal_notified, self._reclaim_warned):
            st.discard(job_id)
        if job_id in self._preempted:  # a SIGSTOPped job that ended: never SIGCONT its (reusable) pgid
            self._preempted.remove(job_id)

    def _watch_exit(self, pid: int):
        """Wake the tick the moment a job leader exits (pidfd readable), so its reclaim and
        the next admission do not wait for the periodic tick. Best effort: the tick still polls."""
        try:
            fd = os.pidfd_open(pid)
            loop = asyncio.get_running_loop()
        except (AttributeError, OSError, RuntimeError):
            return
        self._exit_fds[pid] = fd

        def exited():
            self._unwatch_exit(pid)
            self._wake.set()
        loop.add_reader(fd, exited)

    def _unwatch_exit(self, pid: int):
        fd = self._exit_fds.pop(pid, None)
        if fd is None:
            return
        try:
            asyncio.get_running_loop().remove_reader(fd)
        except RuntimeError:
            pass
        os.close(fd)


_WAKE_OPS = frozenset({"submit", "cancel", "resume", "set", "release"})


def _sd_notify(msg: bytes):
    """sd_notify(3) without libsystemd: tell a Type=notify unit's manager we are ready."""
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return
    if addr.startswith("@"):
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM | socket.SOCK_CLOEXEC) as s:
            s.connect(addr)
            s.sendall(msg)
    except OSError:
        log.warning("sd_notify to %s failed", addr)


def _describe(job: Job) -> dict:
    """Title, one-line origin and the origin itself, for CLI and widget."""
    t = (origin.title(job.spec.cmd, job.spec.label) if job.kind == "job"
         else job.spec.label or f"lease {job.spec.lease_holder}")
    return {"title": t, "label": job.spec.label, "from": origin.summary(job.spec.origin),
            "origin": job.spec.origin}


def _run_client_gone(job: Job) -> str | None:
    """Why the `gpu-wait run` client that owns this job is gone, or None."""
    for w in (job.spec.origin or {}).get("owners", []):
        if w.get("what") == origin.RUN_CLIENT and not origin.alive(w):
            return f"{w['what']} client (pid {w['pid']}) exited"
    return None


def _owner_gone(job: Job, panes: set[str] | None) -> str | None:
    """Why the session that launched a running job is gone, or None. A gone
    run client is not reported: _cancel_orphans ends that job instead."""
    o = job.spec.origin or {}
    for w in o.get("owners", []):
        if w.get("what") != origin.RUN_CLIENT and not origin.alive(w):
            return f"{w['what']} (pid {w['pid']}) exited"
    pane = (o.get("herdr") or {}).get("pane_id")
    if pane and panes is not None and pane not in panes:
        return f"herdr pane {pane} is closed"
    return None


def _herdr_panes() -> set[str] | None:
    """Live herdr pane ids; None when herdr cannot be asked (then nothing is called closed)."""
    try:
        return {p["pane_id"] for p in origin._herdr("herdr", "pane", "list")["panes"]}
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return None


def _scope_job(pid: int) -> str | None:
    """Job id when pid lives in a cpu-room job's scope (gwr-<id>.scope)."""
    d = cpu.cgroup_dir(pid)
    name = d.name if d else ""
    return name[4:-6] if name.startswith("gwr-") and name.endswith(".scope") else None


def _rooms(req: dict) -> tuple[str, ...]:
    """`room` of a hold/release request: one room, or "all"."""
    room = req.get("room") or "gpu"
    if room == "all":
        return models.ROOMS
    if room not in models.ROOMS:
        raise BadRequest(f"unknown room: {room}")
    return (room,)


def _card(job: Job) -> dict:
    """Fields every widget job card shows, running or waiting."""
    d = _describe(job)
    o = job.spec.origin
    return {"id": job.id, "state": job.state, "kind": job.kind, "title": d["title"],
            "from": d["from"], "repo": o.get("repo"), "agent": o.get("agent"),
            "pane": (o.get("herdr") or {}).get("pane_id"),
            "cmd": " ".join(job.spec.cmd or []), "cwd": job.spec.cwd,
            "submitted_at": job.submitted_at, "priority": job.priority, "room": job.spec.room,
            "cores": job.spec.cores, "mem_gb": job.spec.mem_gb}


def _size(path: Path) -> int:
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _tail_chunks(path: Path, n: int) -> list[str]:
    if not path.exists():
        return []
    text = path.read_text(errors="replace")
    if not text:
        return []
    return ["".join(text.splitlines(keepends=True)[-n:])]


def _pick_order(jobs: list[Job], now: float) -> list[Job]:
    """Preference order used for queue positions (pick_next applied repeatedly)."""
    remaining = list(jobs)
    ordered: list[Job] = []
    while remaining:
        chosen = pick_next(remaining, now)
        if chosen is None:
            ordered.extend(remaining)
            break
        ordered.append(chosen)
        remaining = [j for j in remaining if j is not chosen]
    return ordered


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="gpu-waitd", description=__doc__)
    p.add_argument("--db", help="sqlite path (default: ~/.local/state/gpuwaitingroom/jobs.db)")
    p.add_argument("--socket", help="unix socket path")
    p.add_argument("--runs", help="run dir root")
    p.add_argument("--tick", type=float, default=config.TICK_S)
    p.add_argument("--strict-reclaim", action="store_true",
                   help="hold the queue when reclaim times out instead of proceeding")
    p.add_argument("--reclaim-timeout", type=float, default=config.RECLAIM_TIMEOUT_S)
    p.add_argument("--thermal-max-c", type=float, default=None,
                   help="no admission above this edge temperature")
    p.add_argument("--on-idle", default=None,
                   help="run CMD once when the queue empties and once when it refills")
    p.add_argument("--state-json", default=None,
                   help="path of the live state file for the plasmoid (default: $XDG_RUNTIME_DIR/gpu-waiting-room/state.json)")
    p.add_argument("--cpu-reserve-threads", type=float, default=config.CPU_RESERVE_THREADS,
                   help="threads the cpu room leaves free for the desktop")
    p.add_argument("--cpu-reserve-gb", type=float, default=config.CPU_RESERVE_GB,
                   help="RAM the cpu room leaves free for the desktop")
    p.add_argument("--idle-flag-min", type=float, default=config.IDLE_FLAG_MIN,
                   help="flag a running job whose GPU stayed under 5%% busy this many minutes")
    p.add_argument("--preempt-wait", type=float, default=config.PREEMPT_WAIT_S, metavar="S",
                   help="a waiter that waited this long stops a running --preemptible job and the job is requeued "
                        "(env GPUWR_PREEMPT_WAIT_S, default 600)")
    p.add_argument("--preempt-min-run", type=float, default=config.PREEMPT_MIN_RUN_S, metavar="S",
                   help="a job that started less than this ago is never preempted (default 300)")
    p.add_argument("--low-use-s", type=float, default=config.LOW_USE_S, metavar="S",
                   help=f"an exclusive job under {config.LOW_USE_BUSY_PCT}%% GPU busy this long while others wait "
                        "becomes shared (env GPUWR_LOW_USE_S, default 300)")
    return p


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    args = build_parser().parse_args(argv)
    daemon = Daemon(db_path=args.db, socket_path=args.socket, runs_dir=args.runs,
                    tick_s=args.tick, strict_reclaim=args.strict_reclaim,
                    reclaim_timeout_s=args.reclaim_timeout,
                    thermal_max_c=args.thermal_max_c, on_idle=args.on_idle,
                    idle_flag_s=args.idle_flag_min * 60,
                    cpu_reserve_threads=args.cpu_reserve_threads,
                    cpu_reserve_gb=args.cpu_reserve_gb,
                    preempt_wait_s=args.preempt_wait,
                    preempt_min_run_s=args.preempt_min_run, low_use_s=args.low_use_s,
                    state_path=Path(args.state_json) if args.state_json else config.default_state_json())
    try:
        asyncio.run(daemon.run_forever())
    except DaemonError as exc:
        print(f"gpu-waitd: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
