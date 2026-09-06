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
import subprocess
import sys
import time
from collections import deque
from pathlib import Path

from gpuwaitingroom import __version__, config, procs, runner, telemetry
from gpuwaitingroom.db import DB, acquire_daemon_lock, new_job_id
from gpuwaitingroom.models import (CANCELLED, FAILED, RECLAIMING, RUNNING,
                                   STARTING, SUCCEEDED, TERMINAL, WAITING, Job,
                                   JobSpec)
from gpuwaitingroom.protocol import encode
from gpuwaitingroom.scheduler import effective_priority, pick_next, transition

log = logging.getLogger("gpuwaitd")


class DaemonError(Exception):
    pass


class Daemon:
    def __init__(self, *, db_path=None, socket_path=None, runs_dir=None,
                 tick_s: float = config.TICK_S, strict_reclaim: bool = False,
                 reclaim_timeout_s: float = config.RECLAIM_TIMEOUT_S,
                 thermal_max_c: float | None = None, on_idle: str | None = None,
                 state_path: Path | None = None,
                 card_dir: str | None = None,
                 sample_interval_s: float = config.SAMPLE_INTERVAL_S):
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
        self.db: DB | None = None
        self._lock_fd: int | None = None
        self._server = None
        self._tick_task: asyncio.Task | None = None
        self._stopping = asyncio.Event()
        self._stopped = asyncio.Event()
        # job_id -> Popen for supervised jobs; absent => re-attached job
        self._procs: dict[str, object] = {}
        # job_id -> asyncio.Event set when the job reaches a terminal state
        self._terminal: dict[str, asyncio.Event] = {}
        # job_id -> monotonic start of the reclaim wait
        self._reclaim_since: dict[str, float] = {}
        self._reclaim_warned: set[str] = set()
        # jobs whose exit status can never be known (daemon restarted)
        self._reattached: set[str] = set()
        # preempted job ids awaiting SIGCONT when the preemptor ends (phase 10a)
        self._preempted: list[str] = []
        # waiting jobs notified as dependency-blocked (phase 10d)
        self._dep_notified: set[str] = set()
        # telemetry (Phase 2): sampler, ring, baseline, per-job peak tracking
        self._sampler: telemetry.Sampler | None = None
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
        self._peaks: dict[str, float] = {}
        # job_id -> {"leftovers": [...], "vram_delta_gb": float} for the last
        # failed reclaim readiness check (feeds the enhanced timeout warning
        # and the `gpu` op's reclaim payload)
        self._reclaim_info: dict[str, dict] = {}
        # waiting jobs already notified about a thermal hold (one event, not spam)
        self._thermal_notified: set[str] = set()
        # waiting jobs already notified about a deadline escalation (one event)
        self._deadline_notified: set[str] = set()
        # queue was idle and the on-idle hook already fired for this idle stretch
        self._idle_fired = False
        self.state_path: Path | None = state_path
        self._last_state_write = 0.0

    # ------------------------------------------------------------------ ops

    async def handle_line(self, writer, line: bytes) -> bool:
        """Dispatch one request; returns False to close the connection."""
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            writer.write(encode({"ok": False, "error": "invalid JSON"}))
            return True
        op = req.get("op")
        try:
            if op == "submit":
                await self._respond(writer, self.op_submit(req))
            elif op == "status":
                await self._respond(writer, self.op_status(req))
            elif op == "list":
                await self._respond(writer, self.op_list(req))
            elif op == "cancel":
                await self._respond(writer, await self.op_cancel(req))
            elif op == "wait":
                await self._respond(writer, await self.op_wait(req))
            elif op == "logs":
                return await self.op_logs(writer, req)
            elif op == "gpu":
                await self._respond(writer, self.op_gpu(req))
            elif op == "predict":
                await self._respond(writer, self.op_predict(req))
            elif op == "stats":
                await self._respond(writer, self.op_stats(req))
            elif op == "version":
                await self._respond(writer, {"ok": True, "version": __version__})
            else:
                await self._respond(writer, {"ok": False, "error": f"unknown op: {op}"})
        except KeyError:
            await self._respond(writer, {"ok": False, "error": "unknown job_id"})
        except Exception as exc:  # never kill the server on a bad request
            log.exception("op %s failed", op)
            try:
                await self._respond(writer, {"ok": False,
                                             "error": f"{type(exc).__name__}: {exc}"})
            except Exception:
                pass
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
            "after": job.spec.after,
            "client": job.spec.client,
            "lease_holder": job.spec.lease_holder,
            "cmd": " ".join(job.spec.cmd) if job.kind == "job" else None,
            "peak_vram_gb": job.peak_vram_gb,
            "wall_s": job.wall_s,
        }

    def op_status(self, req: dict) -> dict:
        job = self.db.get_job(req["job_id"])
        if job is None:
            raise KeyError(req["job_id"])
        events = [{"id": e.id, "ts": e.ts, "state": e.state, "msg": e.msg}
                  for e in self.db.events(job.id, limit=5)]
        return {"ok": True, "job": self._payload(job), "events": events}

    def op_list(self, req: dict) -> dict:
        state = req.get("state")
        all_jobs = self.db.list_jobs()
        jobs = [j for j in all_jobs if state is None or j.state == state]
        now = time.time()
        waiting = self.db.list_jobs(state=WAITING)
        order = {j.id: i for i, j in enumerate(_pick_order(waiting, now))}
        rows = []
        for j in jobs:
            p = self._payload(j, now)
            p["queue_position"] = order.get(j.id)
            rows.append(p)
        return {"ok": True, "jobs": rows,
                "queue_depth": len([j for j in all_jobs if j.state == WAITING])}

    def op_stats(self, req: dict) -> dict:
        """Aggregate terminal jobs: totals, queue wait, and per-fingerprint rows."""
        days = req.get("days")
        since = time.time() - float(7 if days is None else days) * 86400
        limit = int(req.get("limit") if req.get("limit") is not None else 20)
        jobs = [j for j in self.db.list_jobs()
                if j.state in TERMINAL and j.ended_at and j.ended_at >= since]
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
        return {
            "ok": True, "days": (time.time() - since) / 86400,
            "jobs": len(jobs),
            "succeeded": sum(j.state == SUCCEEDED for j in jobs),
            "failed": sum(j.state == FAILED for j in jobs),
            "cancelled": sum(j.state == CANCELLED for j in jobs),
            "busy_s": sum(j.wall_s or 0 for j in jobs),
            "median_queue_wait_s": med([j.started_at - j.submitted_at
                                        for j in jobs if j.started_at]),
            "rows": rows[:limit],
        }

    def op_gpu(self, req: dict) -> dict:
        sample = self._latest_sample or {}
        temp_milli = sample.get("temp_milli")
        power = sample.get("power_watts")
        reclaiming = [j for j in self.db.active_jobs() if j.state == RECLAIMING]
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
            "power_w": round(power, 1) if power is not None else None,
            "baseline_bytes": self._baseline_bytes,
            "ring": list(self._ring),
            "reclaim": reclaim,
            "thermal_hold": self._thermal_hold_active(),
            "budget_bytes": self._budget_bytes(),
            "declared_bytes": sum(self._declared_bytes(j) for j in self.db.active_jobs()
                                  if j.state == RUNNING),
        }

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
        waiting = self.db.list_jobs(state=WAITING)
        ahead = [j for j in _pick_order(waiting, now)
                 if effective_priority(j, now) >= spec.priority]
        wait_s = 0.0
        for j in ahead:
            jfp = telemetry.fingerprint_of(j.spec.cmd) if j.spec.cmd else ""
            wait_s += (telemetry.predict_wall(self.db, jfp) if jfp else None) or 0.0
        running = [j for j in self.db.active_jobs() if j.state == RUNNING]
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

    async def op_cancel(self, req: dict) -> dict:
        job = self.db.get_job(req["job_id"])
        if job is None:
            raise KeyError(req["job_id"])
        if job.state == WAITING:
            transition(self.db, job.id, CANCELLED, msg="cancelled by user")
            return {"ok": True, "job_id": job.id, "state": CANCELLED}
        if job.state in (STARTING, RUNNING, RECLAIMING):
            if job.state == RECLAIMING:
                if job.end_state is None:
                    self.db.update_job(job.id, end_state=CANCELLED)
                    self.db.add_event(job.id, CANCELLED, "cancel during reclaim")
                return {"ok": True, "job_id": job.id, "state": "cancelling"}
            # mark the outcome first: the supervisor honours end_state on exit
            self.db.update_job(job.id, end_state=CANCELLED)
            self.db.add_event(job.id, CANCELLED, "cancel requested by user")
            await self._kill(job)
            return {"ok": True, "job_id": job.id, "state": "cancelling"}
        return {"ok": True, "job_id": job.id, "state": job.state,
                "already_terminal": True}

    async def op_wait(self, req: dict) -> dict:
        job_id = req["job_id"]
        timeout = req.get("timeout")
        ev = self._ensure_terminal(job_id)
        job = self.db.get_job(job_id)
        if job is None:
            raise KeyError(job_id)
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
        job_id = req["job_id"]
        job = self.db.get_job(job_id)
        if job is None or not job.run_dir:
            await self._respond(writer, {"ok": False, "error": "no log output yet"})
            return True
        follow = bool(req.get("follow"))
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
                            writer.write(encode({"ok": True,
                                                 "text": data.decode(errors="replace")}))
                fresh = self.db.get_job(job_id)
                done = fresh is not None and fresh.state in TERMINAL
                all_eof = all(_size(base / n) <= offsets[n]
                              for n in ("stdout.log", "stderr.log"))
                if done and all_eof:
                    writer.write(encode({"ok": True, "done": True}))
                    await writer.drain()
                    return True
                await asyncio.sleep(self.tick_s * 2)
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
        self._kfd_baseline = telemetry.kfd_holder_pids()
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
            # wait_closed forever; drop them, clients reconnect
            self._server.close_clients()
            await self._server.wait_closed()
            self._server = None
        if self._tick_task is not None:
            self._tick_task.cancel()
            try:
                await self._tick_task
            except asyncio.CancelledError:
                pass
            self._tick_task = None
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
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                keep = await self.handle_line(writer, line)
                if not keep:
                    break
        except (ConnectionResetError, asyncio.IncompleteReadError):
            pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def _tick_loop(self):
        while not self._stopping.is_set():
            try:
                await asyncio.sleep(self.tick_s)
                self._tick()
            except asyncio.CancelledError:
                break
            except Exception:
                log.exception("tick failed")

    def _tick(self):
        now = time.time()
        self._maybe_sample()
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
        """Slot accounting for leases; heartbeat enforcement arrives Phase 3."""
        self._check_timeout(job, now)

    def _check_timeout(self, job: Job, now: float):
        if job.end_state is None and job.spec.timeout_s and job.started_at:
            if now >= job.started_at + job.spec.timeout_s:
                self.db.update_job(job.id, end_state=FAILED, error="timeout")
                self.db.add_event(job.id, FAILED,
                                  f"timeout after {job.spec.timeout_s}s; killing tree")
                asyncio.create_task(self._kill(job))

    def _on_exit(self, job: Job, exit_code: int | None):
        if job.end_state is None:
            if exit_code == 0:
                self.db.update_job(job.id, end_state=SUCCEEDED, exit_code=0)
            elif exit_code is not None:
                self.db.update_job(job.id, end_state=FAILED, exit_code=exit_code,
                                   error=f"exit code {exit_code}")
            else:
                # Re-attached job vanished while we were away: status unknowable.
                # Favour success (the job ran its course); the event notes it.
                self.db.update_job(job.id, end_state=SUCCEEDED)
        msg = f"process exited (code {exit_code})" if exit_code is not None \
            else "process gone; re-attached supervision ended"
        self._to_reclaim(job, msg)

    def _to_reclaim(self, job: Job, msg: str):
        if job.state != RUNNING:
            return
        self._procs.pop(job.id, None)
        self._reattached.discard(job.id)
        self._reclaim_since[job.id] = time.monotonic()
        transition(self.db, job.id, RECLAIMING, msg=msg)

    def _step_reclaim(self, job: Job):
        if any(a.state == RUNNING for a in self.db.active_jobs()):
            self._finalize(job)  # others still hold the card; nothing to compare
            return
        if job.end_state is None:
            self._force_terminal(job, FAILED, "daemon restart during reclaim")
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
        self._ring.append({"ts": time.time(), "used": used})

        active = bool(self.db.active_jobs())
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
                self._collecting_baseline = False
                self._baseline_samples = []

        baseline = self._baseline_bytes if self._baseline_bytes is not None else used
        for job in self.db.active_jobs():
            if job.state == RUNNING and job.kind == "job":
                delta = max(0, used - baseline)
                self._peaks[job.id] = max(self._peaks.get(job.id, 0), delta)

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
        if ready:
            self._reclaim_info.pop(job.id, None)
        else:
            self._reclaim_info[job.id] = {
                "leftovers": sorted(leftovers),
                "vram_delta_gb": round(max(0, used - self._baseline_bytes) / 1024**3, 3),
            }
        return ready

    def _finalize(self, job: Job):
        end = job.end_state or FAILED
        now = time.time()
        wall = (now - job.started_at) if job.started_at else None
        if job.id in self._peaks:
            peak_gb = round(self._peaks.pop(job.id) / 1024**3, 3)
            self.db.update_job(job.id, peak_vram_gb=peak_gb)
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

    # ---- admission

    def _admit(self, now: float):
        active = self.db.active_jobs()
        waiting = self.db.list_jobs(state=WAITING)
        waiting = [j for j in waiting if not self._dep_blocked(j)]
        boosts = self._boosts(now)
        if active:
            if self._try_preempt(active, waiting, now, boosts):
                return
            job = pick_next(waiting, now, boosts)
            if job is None or not self._fits_alongside(job, active):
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
        if self._idle_since is not None and self.on_idle_cmd:
            subprocess.Popen(self.on_idle_cmd, shell=True, start_new_session=True)
            log.info("on-idle refill hook fired: %s", self.on_idle_cmd)
        self._idle_since = None
        self._idle_fired = False
        self._start_job(job)

    # ---- shared admission (one rule for residents, leases and concurrency)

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

    def _fits_alongside(self, job: Job, active: list[Job]) -> bool:
        """Any job joins running *shared* jobs when declared VRAM fits the budget.

        `shared` means "others may run alongside me"; a non-shared job can still
        join residents, but nothing joins it while it runs.
        """
        if not all(a.spec.shared and a.state == RUNNING for a in active):
            return False
        budget = self._budget_bytes()
        if budget is None:
            return False
        return self._declared_bytes(job) + sum(self._declared_bytes(a) for a in active) <= budget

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
            self._force_terminal(job, FAILED, f"cannot create run dir: {exc}")
            return
        self.db.update_job(job.id, run_dir=str(run_dir))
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
        try:
            proc = runner.launch(job.spec, job.id, run_dir)
        except Exception as exc:
            transition(self.db, job.id, FAILED, error=f"spawn failed: {exc}",
                       msg=f"spawn failed: {exc}")
            self._terminal_event(job.id).set()
            self._after_terminal(job.id, FAILED)
            return
        self._procs[job.id] = proc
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
            self._force_terminal(job, FAILED, "dependency failed")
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
        self._maybe_write_state(now)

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
                           ("vram_used", "vram_total", "busy_percent", "temp_c", "power_w")}
        running = None
        queue = []
        for j in self.db.active_jobs():
            if j.state != RUNNING:
                continue
            fp = telemetry.fingerprint_of(j.spec.cmd) if j.spec.cmd else ""
            wall = telemetry.predict_wall(self.db, fp) if fp else None
            elapsed = now - j.started_at if j.started_at else None
            running = {"id": j.id, "cmd": " ".join(j.spec.cmd or []), "kind": j.kind,
                       "elapsed_s": elapsed,
                       "predicted_remaining_s": (max(0.0, wall - elapsed)
                                                 if wall is not None and elapsed is not None
                                                 else None)}
            break
        waiting = self.db.list_jobs(state=WAITING)
        for j in _pick_order(waiting, now):
            fp = telemetry.fingerprint_of(j.spec.cmd) if j.spec.cmd else ""
            queue.append({"id": j.id, "cmd": " ".join(j.spec.cmd or []),
                          "effective_priority": effective_priority(j, now),
                          "predicted_wall_s": telemetry.predict_wall(self.db, fp) if fp else None})
        processes = [{"pid": pr.pid, "name": pr.comm, "vram_kib": pr.vram_kib, "gtt_kib": pr.gtt_kib,
                      "klass": pr.klass, "job_id": pr.job_id, "managed": pr.managed}
                     for pr in sorted(procs.scan(), key=lambda x: -x.vram_kib)]
        return {"ts": now, "telemetry": telemetry_block, "ring": gpu.get("ring", []),
                "baseline_bytes": gpu.get("baseline_bytes"), "reclaim": gpu.get("reclaim"),
                "thermal_hold": gpu.get("thermal_hold", False),
                "budget_bytes": gpu.get("budget_bytes"), "declared_bytes": gpu.get("declared_bytes"),
                "running": running, "queue": queue, "processes": processes}

    def _after_terminal(self, job_id: str, end_state: str):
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

    def _resume_preempted(self, now: float):
        if not self._preempted:
            return
        active = self.db.active_jobs()
        if any(j.id not in self._preempted for j in active):
            return  # preemptor (or something else) still holds the slot
        job_id = self._preempted.pop(0)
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
                self._force_terminal(job, FAILED, "daemon restart during start")
            elif job.state == RUNNING:
                if job.kind == "lease":
                    self.db.add_event(job.id, RUNNING,
                                      "daemon restarted; lease retained")
                    continue
                if job.pid and runner.pid_alive(job.pid):
                    self._reattached.add(job.id)
                    self.db.add_event(job.id, RUNNING,
                                      f"daemon restarted; re-attached to pid {job.pid}")
                else:
                    self._force_terminal(job, FAILED, "daemon restart")
            elif job.state == RECLAIMING:
                if job.end_state is None:
                    self._force_terminal(job, FAILED, "daemon restart during reclaim")
                else:
                    self._reclaim_since[job.id] = time.monotonic()

    def _force_terminal(self, job: Job, end: str, msg: str):
        self.db.update_job(job.id, state=end, ended_at=time.time(), error=msg)
        self.db.add_event(job.id, end, msg)
        self._terminal_event(job.id).set()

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
    return p


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    args = build_parser().parse_args(argv)
    daemon = Daemon(db_path=args.db, socket_path=args.socket, runs_dir=args.runs,
                    tick_s=args.tick, strict_reclaim=args.strict_reclaim,
                    reclaim_timeout_s=args.reclaim_timeout,
                    thermal_max_c=args.thermal_max_c, on_idle=args.on_idle,
                    state_path=Path(args.state_json) if args.state_json else config.default_state_json())
    try:
        asyncio.run(daemon.run_forever())
    except DaemonError as exc:
        print(f"gpu-waitd: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
