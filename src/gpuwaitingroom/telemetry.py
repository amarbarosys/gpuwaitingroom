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
import json
import os
import shlex
import socket
from pathlib import Path

_GIB = 1024**3
LACT_SOCKET = "/run/lactd.sock"
CAP_KEYS = ("lact_profile", "sclk_max_mhz", "mclk_max_mhz", "power_cap_w")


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
            "temp_milli": _read_int(hwmon / "temp1_input") if hwmon else None,  # edge (thermal hold uses it)
            "junction_milli": _read_int(hwmon / "temp2_input") if hwmon else None,  # hotspot, 8-10 C above edge
            "mem_temp_milli": _read_int(hwmon / "temp3_input") if hwmon else None,
            "power_watts": power_micro / 1e6 if power_micro is not None else None,
        }

    def caps(self, sock_path: str = LACT_SOCKET) -> dict[str, int | float | str | None]:
        """What the card is allowed to do right now: LACT profile, OD clock maxima
        and power cap, read back from lactd and sysfs (never from LACT's config)."""
        out: dict[str, int | float | str | None] = dict.fromkeys(CAP_KEYS)
        out["lact_profile"] = lact_profile(sock_path)
        if self.card_dir is None:
            return out
        try:
            od = (self.card_dir / "pp_od_clk_voltage").read_text()
        except OSError:
            od = ""
        out["sclk_max_mhz"] = _od_max_mhz(od, "OD_SCLK")
        out["mclk_max_mhz"] = _od_max_mhz(od, "OD_MCLK")
        hwmon = self._hwmon_dir()
        cap = _read_int(hwmon / "power1_cap") if hwmon else None
        out["power_cap_w"] = cap / 1e6 if cap is not None else None
        return out


def fmt_caps(c: dict) -> str:
    """One line: "Miner-125 sclk<=1400 mclk<=1250 MHz 290 W"."""
    if not c or all(c.get(k) is None for k in CAP_KEYS):
        return "unknown"
    def v(k, f="{}"):
        return f.format(c[k]) if c.get(k) is not None else "?"
    return (f"{c.get('lact_profile') or 'no-lact'} sclk<={v('sclk_max_mhz')} "
            f"mclk<={v('mclk_max_mhz')} MHz {v('power_cap_w', '{:g}')} W")


def lact_profile(sock_path: str = LACT_SOCKET, timeout_s: float = 0.5) -> str | None:
    """Active LACT profile from lactd's socket: its name, "default" when no profile
    is selected, None when lactd is absent or answers with an error."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout_s)
            s.connect(sock_path)
            s.sendall(b'{"command":"list_profiles","args":{}}\n')
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
        reply = json.loads(buf)
        if reply.get("status") != "ok":
            return None
        return reply["data"]["current_profile"] or "default"
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _od_max_mhz(text: str, section: str) -> int | None:
    """Upper clock of an OD_SCLK/OD_MCLK block in pp_od_clk_voltage ("1: 1400Mhz")."""
    lines = text.splitlines()
    try:
        i = lines.index(f"{section}:")
    except ValueError:
        return None
    vals = []
    for line in lines[i + 1:]:
        if not line[:1].isdigit():
            break
        try:
            vals.append(int(line.split(":", 1)[1].strip().lower().removesuffix("mhz")))
        except (IndexError, ValueError):
            return None
    return max(vals) if vals else None


def pci_address(card_dir: str | None) -> str | None:
    """"/sys/class/drm/card1/device" -> "0000:03:00.0" (its symlink target)."""
    if card_dir is None:
        return None
    name = os.path.basename(os.path.realpath(card_dir))
    return name if name.count(":") == 2 else None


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


def _measured(job) -> bool:
    """A run whose room telemetry completed (VRAM peak, or CPU seconds)."""
    return (job.cpu_s if job.spec.room == "cpu" else job.peak_vram_gb) is not None


def predict_wall(db, fingerprint: str) -> float | None:
    # succeeded runs only: a run killed early (OOM, cancel) is short, and made a 20-min sweep look like a small job
    usable = [j for j in db.fingerprint_history(fingerprint) if _measured(j) and j.state == "succeeded"]
    if not usable:
        return None
    return max(j.wall_s for j in usable)
