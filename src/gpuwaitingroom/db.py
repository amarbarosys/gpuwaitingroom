"""SQLite persistence: WAL, crash-safe, single-daemon flock guard.

One connection per process (daemon: asyncio loop thread; CLI: per invocation).
WAL lets the CLI read while the daemon writes.
"""

from __future__ import annotations

import json
import os
import random
import sqlite3
import time
from pathlib import Path

from gpuwaitingroom.models import TERMINAL, Event, Job, JobSpec

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  spec TEXT NOT NULL,
  priority INTEGER NOT NULL,
  state TEXT NOT NULL,
  submitted_at REAL NOT NULL,
  started_at REAL,
  ended_at REAL,
  pid INTEGER,
  pgid INTEGER,
  exit_code INTEGER,
  error TEXT,
  run_dir TEXT,
  end_state TEXT,
  fingerprint TEXT,
  peak_vram_gb REAL,
  wall_s REAL,
  cause TEXT,
  mean_busy_pct REAL,
  idle_s REAL
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id TEXT NOT NULL,
  ts REAL NOT NULL,
  state TEXT NOT NULL,
  msg TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS jobs_queue ON jobs(state, priority, submitted_at);
CREATE INDEX IF NOT EXISTS jobs_fingerprint ON jobs(fingerprint, ended_at);
CREATE INDEX IF NOT EXISTS jobs_submitted ON jobs(submitted_at);
CREATE INDEX IF NOT EXISTS events_job ON events(job_id, id);
CREATE TABLE IF NOT EXISTS hold (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  reason TEXT NOT NULL,
  held_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS holds (
  room TEXT PRIMARY KEY,
  reason TEXT NOT NULL,
  held_at REAL NOT NULL
);
"""

_JOB_COLUMNS = {
    "state", "started_at", "ended_at", "pid", "pgid", "exit_code", "error",
    "run_dir", "end_state", "fingerprint", "peak_vram_gb", "wall_s",
    "cause", "mean_busy_pct", "idle_s", "cpu_s", "peak_rss_gb", "energy_wh",
    "lact_profile", "sclk_max_mhz", "mclk_max_mhz", "power_cap_w",
    "submitted_at", "preemptions",
}

# Columns added after the first release: (name, type). Older databases get
# them via ALTER TABLE; existing rows read NULL.
_ADDED_COLUMNS = (("cause", "TEXT"), ("mean_busy_pct", "REAL"), ("idle_s", "REAL"),
                  ("cpu_s", "REAL"), ("peak_rss_gb", "REAL"), ("energy_wh", "REAL"),
                  ("lact_profile", "TEXT"), ("sclk_max_mhz", "INTEGER"),
                  ("mclk_max_mhz", "INTEGER"), ("power_cap_w", "REAL"),
                  ("preemptions", "INTEGER"))

_ID_ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyz"


def _b36(n: int) -> str:
    s = ""
    while n:
        n, r = divmod(n, 36)
        s = _ID_ALPHABET[r] + s
    return s or "0"


def new_job_id() -> str:
    """base36 millis + 4 random chars: sortable, short enough to type."""
    return _b36(int(time.time() * 1000)) + "".join(random.choices(_ID_ALPHABET, k=4))


def acquire_daemon_lock(db_path: Path) -> int:
    """Exclusive non-blocking flock on the db file. Returns fd, or -1 when held."""
    import fcntl

    fd = os.open(db_path, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return -1
    return fd


class IllegalTransition(ValueError):
    pass


class DB:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            self.path.touch()
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        # sorts stay in RAM: a full-history ORDER BY spilled 36 MB to /var/tmp per call
        self.conn.execute("PRAGMA temp_store=MEMORY")
        self.conn.executescript(_SCHEMA)
        have = {r["name"] for r in self.conn.execute("PRAGMA table_info(jobs)")}
        for name, typ in _ADDED_COLUMNS:
            if name not in have:
                self.conn.execute(f"ALTER TABLE jobs ADD COLUMN {name} {typ}")
        # the single pre-rooms hold was a GPU hold
        self.conn.execute("INSERT OR IGNORE INTO holds (room, reason, held_at) "
                          "SELECT 'gpu', reason, held_at FROM hold WHERE id = 1")
        self.conn.execute("DELETE FROM hold")
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    # ---- jobs ----

    def insert_job(self, job: Job) -> None:
        self.conn.execute(
            """INSERT INTO jobs (id, kind, spec, priority, state, submitted_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (job.id, job.kind, json.dumps(job.spec.to_dict()), job.priority,
             job.state, job.submitted_at),
        )
        self.conn.commit()

    def update_job(self, job_id: str, **fields) -> None:
        bad = set(fields) - _JOB_COLUMNS
        if bad:
            raise ValueError(f"not a job column: {sorted(bad)}")
        if not fields:
            return
        sets = ", ".join(f"{c} = ?" for c in fields)
        self.conn.execute(f"UPDATE jobs SET {sets} WHERE id = ?",
                          (*fields.values(), job_id))
        self.conn.commit()

    def update_spec(self, job_id: str, spec: JobSpec) -> None:
        """Persist an edited spec; the priority column follows spec.priority."""
        self.conn.execute("UPDATE jobs SET spec = ?, priority = ? WHERE id = ?",
                          (json.dumps(spec.to_dict()), spec.priority, job_id))
        self.conn.commit()

    def get_job(self, job_id: str) -> Job | None:
        row = self.conn.execute("SELECT * FROM jobs WHERE id = ?",
                                (job_id,)).fetchone()
        return self._to_job(row) if row else None

    def list_jobs(self, state: str | list[str] | None = None, limit: int | None = None) -> list[Job]:
        sql = "SELECT * FROM jobs"
        args: tuple = ()
        if state is not None:
            args = (state,) if isinstance(state, str) else tuple(state)
            sql += f" WHERE state IN ({','.join('?' * len(args))})"
        sql += " ORDER BY submitted_at"
        if limit is not None:
            sql += " LIMIT ?"
            args = (*args, limit)
        return [self._to_job(r) for r in self.conn.execute(sql, args)]

    def active_jobs(self) -> list[Job]:
        from gpuwaitingroom.models import ACTIVE

        marks = ",".join("?" * len(ACTIVE))
        rows = self.conn.execute(
            f"SELECT * FROM jobs WHERE state IN ({marks}) ORDER BY submitted_at",
            tuple(ACTIVE)).fetchall()
        return [self._to_job(r) for r in rows]

    def fingerprint_history(self, fingerprint: str, limit: int = 5) -> list[Job]:
        if not fingerprint:
            return []
        rows = self.conn.execute(
            """SELECT * FROM jobs WHERE fingerprint = ?
               AND state IN (?, ?, ?) AND wall_s IS NOT NULL
               ORDER BY ended_at DESC LIMIT ?""",
            (fingerprint, *tuple(TERMINAL), limit)).fetchall()
        return [self._to_job(r) for r in rows]

    # ---- hold ----

    def get_hold(self, room: str = "gpu") -> dict | None:
        row = self.conn.execute(
            "SELECT reason, held_at FROM holds WHERE room = ?", (room,)).fetchone()
        return {"reason": row["reason"], "held_at": row["held_at"]} if row else None

    def set_hold(self, reason: str, room: str = "gpu") -> dict:
        held_at = time.time()
        self.conn.execute(
            "INSERT INTO holds (room, reason, held_at) VALUES (?, ?, ?) "
            "ON CONFLICT(room) DO UPDATE SET reason = excluded.reason, "
            "held_at = excluded.held_at",
            (room, reason, held_at))
        self.conn.commit()
        return {"reason": reason, "held_at": held_at}

    def clear_hold(self, room: str = "gpu") -> None:
        self.conn.execute("DELETE FROM holds WHERE room = ?", (room,))
        self.conn.commit()

    # ---- events ----

    def add_event(self, job_id: str, state: str, msg: str = "") -> None:
        self.conn.execute(
            "INSERT INTO events (job_id, ts, state, msg) VALUES (?, ?, ?, ?)",
            (job_id, time.time(), state, msg))
        self.conn.commit()

    def events(self, job_id: str, limit: int | None = None) -> list[Event]:
        sql = "SELECT * FROM events WHERE job_id = ? ORDER BY id"
        args: tuple = (job_id,)
        if limit is not None:
            sql += " DESC LIMIT ?"
            args = (job_id, limit)
            rows = self.conn.execute(sql, args).fetchall()
            return [self._to_event(r) for r in reversed(rows)]
        return [self._to_event(r) for r in self.conn.execute(sql, args)]

    # ---- helpers ----

    @staticmethod
    def _to_job(row: sqlite3.Row) -> Job:
        return Job(
            id=row["id"],
            kind=row["kind"],
            state=row["state"],
            priority=row["priority"],
            submitted_at=row["submitted_at"],
            spec=JobSpec.from_dict(json.loads(row["spec"] or "{}")),
            started_at=row["started_at"],
            ended_at=row["ended_at"],
            pid=row["pid"],
            pgid=row["pgid"],
            exit_code=row["exit_code"],
            error=row["error"],
            run_dir=row["run_dir"],
            end_state=row["end_state"],
            fingerprint=row["fingerprint"],
            peak_vram_gb=row["peak_vram_gb"],
            wall_s=row["wall_s"],
            cause=row["cause"],
            mean_busy_pct=row["mean_busy_pct"],
            idle_s=row["idle_s"],
            cpu_s=row["cpu_s"],
            peak_rss_gb=row["peak_rss_gb"],
            energy_wh=row["energy_wh"],
            lact_profile=row["lact_profile"],
            sclk_max_mhz=row["sclk_max_mhz"],
            mclk_max_mhz=row["mclk_max_mhz"],
            power_cap_w=row["power_cap_w"],
            preemptions=row["preemptions"],
        )

    @staticmethod
    def _to_event(row: sqlite3.Row) -> Event:
        return Event(id=row["id"], job_id=row["job_id"], ts=row["ts"],
                     state=row["state"], msg=row["msg"])
