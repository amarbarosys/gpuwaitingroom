"""sysfs GPU sampler, /dev/kfd holder scan, and fingerprint-based VRAM/wall predictor.

Conservative choices (no spec ambiguity left unresolved):
- detect_card_dir walks `card*` entries in sorted order and returns the first match,
  giving deterministic behaviour across runs/tests.
- Sampler picks the first `hwmon*` dir under `<card_dir>/hwmon` (sorted); real cards
  expose exactly one.
- Any missing/unreadable/non-numeric sysfs file yields None rather than raising.
- kfd_holder_pids treats a symlink read failure (race, permission, vanished pid) as
  "this fd/pid doesn't hold it" and moves on; it never raises.
"""

from __future__ import annotations

import hashlib
import os
import shlex
from pathlib import Path

_GIB = 1024**3


def _read_int(path: Path) -> int | None:
    try:
        return int(path.read_text().strip())
    except (OSError, ValueError):
        return None


def detect_card_dir(sys_root: str = "/sys/class/drm") -> str | None:
    root = Path(sys_root)
    if not root.is_dir():
        return None
    for entry in sorted(root.glob("card*")):
        device = entry / "device"
        total = _read_int(device / "mem_info_vram_total")
        if total is not None and total > 8 * _GIB:
            return str(device)
    return None


class Sampler:
    def __init__(self, card_dir: str | None):
        self.card_dir = Path(card_dir) if card_dir is not None else None

    @property
    def disabled(self) -> bool:
        return self.card_dir is None

    def _hwmon_dir(self) -> Path | None:
        if self.card_dir is None:
            return None
        hwmon_root = self.card_dir / "hwmon"
        if not hwmon_root.is_dir():
            return None
        matches = sorted(hwmon_root.glob("hwmon*"))
        return matches[0] if matches else None

    def sample(self) -> dict[str, int | float | None]:
        if self.card_dir is None:
            return {
                "vram_used": None,
                "vram_total": None,
                "busy_percent": None,
                "temp_milli": None,
                "power_watts": None,
            }
        hwmon = self._hwmon_dir()
        power_micro = _read_int(hwmon / "power1_average") if hwmon else None
        return {
            "vram_used": _read_int(self.card_dir / "mem_info_vram_used"),
            "vram_total": _read_int(self.card_dir / "mem_info_vram_total"),
            "busy_percent": _read_int(self.card_dir / "gpu_busy_percent"),
            "temp_milli": _read_int(hwmon / "temp1_input") if hwmon else None,
            "power_watts": power_micro / 1e6 if power_micro is not None else None,
        }


def median(values: list[int]) -> int:
    ordered = sorted(values)
    n = len(ordered)
    mid = n // 2
    if n % 2:
        return ordered[mid]
    return int((ordered[mid - 1] + ordered[mid]) / 2)


def kfd_holder_pids(proc_root: str = "/proc") -> set[int]:
    holders: set[int] = set()
    try:
        entries = list(os.scandir(proc_root))
    except OSError:
        return holders
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        fd_dir = os.path.join(entry.path, "fd")
        try:
            fds = list(os.scandir(fd_dir))
        except (FileNotFoundError, OSError):
            continue
        for fd_entry in fds:
            try:
                target = os.readlink(fd_entry.path)
            except (FileNotFoundError, OSError):
                continue
            if target == "/dev/kfd" or target.endswith("/dev/kfd"):
                holders.add(pid)
                break
    return holders


def _canonical(cmd: list[str]) -> str:
    return shlex.join(cmd).lower()


def fingerprint_of(cmd: list[str]) -> str:
    if not cmd:
        return ""
    return hashlib.sha256(_canonical(cmd).encode()).hexdigest()[:16]


def predict_peak(db, fingerprint: str, slack: float = 0.1) -> tuple[float | None, int]:
    usable = [j for j in db.fingerprint_history(fingerprint) if j.peak_vram_gb is not None]
    if not usable:
        return None, 0
    return max(j.peak_vram_gb for j in usable) * (1 + slack), len(usable)


def predict_wall(db, fingerprint: str) -> float | None:
    usable = [j for j in db.fingerprint_history(fingerprint) if j.peak_vram_gb is not None]
    if not usable:
        return None
    return max(j.wall_s for j in usable)
