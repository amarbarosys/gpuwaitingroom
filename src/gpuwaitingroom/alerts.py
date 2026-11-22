"""Alerts for forgotten jobs and system RAM: evaluate, de-duplicate, notify.

`evaluate` is pure: it takes a snapshot (running jobs, the memory block, the
time) and returns the conditions that hold now. `Alerter` fires each one once
(a desktop notification via notify-send plus a log line) and re-arms it when
the condition clears, so a job that stays idle is announced once, not every
tick. Thresholds come from config.toml `[alerts]` over the defaults below.

Why (2026-10-06): seven headless Brave left by finished test loops held 9 GB,
a Kandinsky job ran beside a compile into a GPU reset, and the box froze
twice on system RAM. The queue saw none of it.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import tomllib
from dataclasses import dataclass
from pathlib import Path

from gpuwaitingroom import config

log = logging.getLogger("gpuwaitd")

DEFAULTS = {
    "timeout_frac": 0.8,       # running job past this share of its --timeout
    "idle_min": config.IDLE_FLAG_MIN,  # holding the card under 5 % busy this long
    "psi_some_pct": 10.0,      # /proc/pressure/memory some avg10 at or above
    "mem_floor_gb": 4.0,       # MemAvailable below
    "owner_check_s": 30.0,     # how often owner pids and herdr panes are checked
    "notify": True,            # false: log lines only
}


def config_path() -> Path:
    env = os.environ.get("GPUWR_CONFIG")
    if env:
        return Path(env)
    base = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    return base / "gpuwaitingroom" / "config.toml"


def load(path: Path | None = None) -> dict:
    """DEFAULTS overlaid with the [alerts] table; unknown keys and bad files are logged and ignored."""
    out = dict(DEFAULTS)
    path = path or config_path()
    try:
        table = tomllib.loads(path.read_text()).get("alerts", {})
    except FileNotFoundError:
        return out
    except (OSError, tomllib.TOMLDecodeError) as exc:
        log.warning("alerts: ignoring %s: %s", path, exc)
        return out
    for k, v in table.items():
        if k not in DEFAULTS or type(v) not in (type(DEFAULTS[k]), int):
            log.warning("alerts: ignoring %s key %r = %r", path, k, v)
            continue
        out[k] = type(DEFAULTS[k])(v)
    return out


@dataclass(frozen=True)
class Alert:
    job_id: str | None  # None: the whole box
    cond: str           # timeout | idle | owner | psi | mem
    title: str
    body: str

    @property
    def key(self) -> tuple[str | None, str]:
        return self.job_id, self.cond

    @property
    def urgent(self) -> bool:
        return self.job_id is None


def _mins(s: float) -> str:
    return f"{s:.0f} s" if s < 90 else f"{s / 60:.0f} min"


def evaluate(jobs: list[dict], memory: dict, th: dict) -> list[Alert]:
    """Conditions holding now. Each job: id, title, room, elapsed_s, timeout_s,
    idle_streak_s, rss_gb, owner_gone (reason or None)."""
    out = []
    for j in jobs:
        name = j["title"]
        t, el = j.get("timeout_s"), j.get("elapsed_s")
        if t and el is not None and el >= th["timeout_frac"] * t:
            out.append(Alert(j["id"], "timeout", f"{name}: {el / t:.0%} of its timeout",
                             f"job {j['id']} ran {_mins(el)} of its {_mins(t)}; "
                             f"it is killed at the timeout"))
        streak = j.get("idle_streak_s")
        if j.get("room") == "gpu" and streak is not None and streak >= th["idle_min"] * 60:
            rss = f", {j['rss_gb']:.1f} GB RAM" if (j.get("rss_gb") or 0) >= 0.05 else ""
            out.append(Alert(j["id"], "idle", f"{name}: holding the GPU idle",
                             f"job {j['id']} under 5 % busy for {_mins(streak)}{rss}; "
                             f"gpu-wait cancel {j['id']} if it is done"))
        if j.get("owner_gone"):
            out.append(Alert(j["id"], "owner", f"{name}: its owner is gone",
                             f"job {j['id']} keeps running but {j['owner_gone']}; "
                             f"gpu-wait cancel {j['id']} if nobody needs it"))
    psi = memory.get("psi_some")
    if psi is not None and psi >= th["psi_some_pct"]:
        out.append(Alert(None, "psi", "RAM pressure",
                         f"tasks stalled on memory {psi:g} % of the last 10 s "
                         f"(full {memory.get('psi_full') or 0:g} %)"))
    avail = memory.get("mem_available")
    if avail is not None and avail < th["mem_floor_gb"] * 1024**3:
        out.append(Alert(None, "mem", "RAM almost gone",
                         f"{avail / 1024**3:.1f} GB available, floor {th['mem_floor_gb']:g} GB"))
    return out


def notify_send(alert: Alert) -> None:
    """Desktop notification; never blocks the daemon, never raises."""
    try:
        subprocess.Popen(["notify-send", "--app-name=GPU waiting room", "--icon=dialog-warning",
                          f"--urgency={'critical' if alert.urgent else 'normal'}",
                          alert.title, alert.body],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError as exc:
        log.warning("alert: notify-send failed: %s", exc)


class Alerter:
    """Fire each (job, condition) once; forget it when it stops holding (re-armed)."""

    def __init__(self, notify=notify_send, enabled: bool = True, log_path: Path | None = None):
        self.notify = notify if enabled else (lambda a: None)
        self.log_path = log_path  # one JSON line per fired alert, for agents (tail -F); written even with notify off
        self.active: dict[tuple, tuple[Alert, float]] = {}

    def _append(self, a: Alert, now: float) -> None:
        if self.log_path is None:
            return
        try:
            with open(self.log_path, "a") as f:
                f.write(json.dumps({"t": round(now, 1), "job": a.job_id, "cond": a.cond, "urgent": a.urgent,
                                    "title": a.title, "body": a.body}) + "\n")
        except OSError as exc:
            log.warning("alert: log append failed: %s", exc)

    def update(self, alerts: list[Alert], now: float) -> list[Alert]:
        """Returns the alerts that fired on this call."""
        current = {a.key: a for a in alerts}
        for key in [k for k in self.active if k not in current]:
            del self.active[key]
        fired = []
        for key, a in current.items():
            if key in self.active:
                self.active[key] = (a, self.active[key][1])  # keep the body fresh, not the time
                continue
            self.active[key] = (a, now)
            fired.append(a)
            log.warning("alert %s%s: %s: %s", a.cond, f" {a.job_id}" if a.job_id else "", a.title, a.body)
            self.notify(a)
            self._append(a, now)
        return fired

    def payload(self) -> list[dict]:
        return [{"job_id": a.job_id, "cond": a.cond, "title": a.title, "body": a.body, "since": t}
                for a, t in sorted(self.active.values(), key=lambda v: v[1])]
