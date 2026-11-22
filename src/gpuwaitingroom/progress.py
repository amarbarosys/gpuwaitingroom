"""How far along a running job is, from the best source available.

Sources, first that answers wins:
  reported  the job wrote `3/10`, `42%` or `0.42` (+ optional note) to
            $GPU_WAITING_ROOM_PROGRESS (`gpu-wait progress` does that)
  log       last tqdm-style `N/M` or `NN%` in the tail of stdout/stderr,
            ignored once the log has been quiet for LOG_STALE_S
  history   elapsed / the longest past run of the same command
  timeout   elapsed / --timeout: an upper bound, never an ETA
"""

from __future__ import annotations

import os
import re
from pathlib import Path

PROGRESS_FILE = "progress"
LOG_TAIL_BYTES = 4096
LOG_STALE_S = 300.0

_RATIO = re.compile(r"(?<![\d/.])(\d+)/(\d+)(?![\d/])")
_PCT = re.compile(r"(?<![\d.])(\d{1,3}(?:\.\d+)?)\s?%")


def parse(text: str) -> tuple[float, str | None] | None:
    """`3/10 note`, `42% note` or `0.42 note` -> (fraction, note)."""
    head, _, note = text.strip().partition(" ")
    try:
        if "/" in head:
            done, total = head.split("/", 1)
            frac = float(done) / float(total)
        elif head.endswith("%"):
            frac = float(head[:-1]) / 100
        else:
            frac = float(head)
    except (ValueError, ZeroDivisionError):
        return None
    if not 0 <= frac <= 1:
        return None
    return frac, note.strip() or None


def from_log_text(text: str) -> float | None:
    """Fraction from the last progress-looking line (tqdm redraws with \\r)."""
    for line in reversed(re.split(r"[\r\n]", text)):
        for m in reversed(list(_RATIO.finditer(line))):
            done, total = int(m.group(1)), int(m.group(2))
            if 0 < total and done <= total:
                return done / total
        m = _PCT.search(line)
        if m and float(m.group(1)) <= 100:
            return float(m.group(1)) / 100
    return None


def _tail(path: Path, n: int) -> str:
    try:
        with open(path, "rb") as f:
            f.seek(max(0, os.path.getsize(path) - n))
            return f.read().decode(errors="replace")
    except OSError:
        return ""


def _from_log(run_dir: Path, now: float) -> float | None:
    best: tuple[float, float] | None = None  # (mtime, frac): freshest log wins
    for name in ("stdout.log", "stderr.log"):
        path = run_dir / name
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        if now - mtime > LOG_STALE_S:
            continue
        frac = from_log_text(_tail(path, LOG_TAIL_BYTES))
        if frac is not None and (best is None or mtime > best[0]):
            best = (mtime, frac)
    return best[1] if best else None


def _linear_eta(elapsed: float, frac: float) -> float | None:
    return elapsed * (1 - frac) / frac if frac >= 0.02 else None


def estimate(run_dir: str | None, elapsed: float, now: float,
             predicted_wall_s: float | None, timeout_s: float | None) -> dict | None:
    """{frac, eta_s, source, note} for a running job, or None when nothing is known."""
    if run_dir:
        base = Path(run_dir)
        try:
            reported = parse((base / PROGRESS_FILE).read_text().strip().splitlines()[-1])
        except (OSError, IndexError):
            reported = None
        if reported is not None:
            frac, note = reported
            return {"frac": frac, "eta_s": _linear_eta(elapsed, frac),
                    "source": "reported", "note": note}
        frac = _from_log(base, now)
        if frac is not None:
            return {"frac": frac, "eta_s": _linear_eta(elapsed, frac),
                    "source": "log", "note": None}
    if predicted_wall_s:
        return {"frac": min(elapsed / predicted_wall_s, 0.99),
                "eta_s": max(0.0, predicted_wall_s - elapsed), "source": "history", "note": None}
    if timeout_s:
        return {"frac": min(elapsed / timeout_s, 1.0), "eta_s": None,
                "source": "timeout", "note": None}
    return None
