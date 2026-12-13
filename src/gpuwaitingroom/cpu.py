"""CPU room telemetry: the kernel files btop reads, sampled as deltas.

  /proc/stat                      total and per-thread busy %
  /sys/class/powercap/*rapl*      package energy counter -> watts (world-readable here)
  cpufreq/scaling_cur_freq        clock
  hwmon k10temp                   Tctl and Tccd*; there is no per-core sensor on
                                  Zen 4, so none is shown (btop maps Tctl onto every core)
  /proc/loadavg, /proc/meminfo    load, RAM, swap
  /proc/pressure/memory           PSI: share of the last 10 s some / all tasks
                                  stalled on memory (the freeze signal)
  /proc/<pid>/stat                per-process CPU seconds and RSS, grouped by
                                  process group so a job's children count as the job

Every reader returns None for what it cannot read; nothing here raises.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

_TICK = os.sysconf("SC_CLK_TCK")
_PAGE = os.sysconf("SC_PAGE_SIZE")
_GIB = 1024**3


def _read(path: Path | str) -> str | None:
    try:
        return Path(path).read_text()
    except OSError:
        return None


def _int(path: Path | str) -> int | None:
    text = _read(path)
    try:
        return int(text.strip()) if text is not None else None
    except ValueError:
        return None


def parse_stat_cpus(text: str) -> dict[str, tuple[int, int]]:
    """/proc/stat -> {"cpu": (busy, total), "cpu0": ...} in clock ticks."""
    out = {}
    for line in text.splitlines():
        if not line.startswith("cpu"):
            break
        name, *vals = line.split()
        v = [int(x) for x in vals[:8]]
        idle = v[3] + v[4]  # idle + iowait
        out[name] = (sum(v) - idle, sum(v))
    return out


def parse_meminfo(text: str) -> dict[str, int]:
    out = {}
    for line in text.splitlines():
        key, _, rest = line.partition(":")
        parts = rest.split()
        if parts and parts[0].isdigit():
            out[key] = int(parts[0]) * 1024
    return out


def parse_psi(text: str) -> dict[str, float]:
    """/proc/pressure/memory -> {"some": avg10, "full": avg10} in percent."""
    out = {}
    for line in text.splitlines():
        kind, *fields = line.split()
        for f in fields:
            if f.startswith("avg10="):
                out[kind] = float(f[6:])
    return out


def pss_bytes(pids, proc_root: str = "/proc") -> int:
    """Sum of Pss over pids (shared pages split between their sharers).

    smaps_rollup walks the page tables: measured 2026-10-06, 25 ms for a
    2.8 GB process, so callers sample it rarely and off the tick."""
    total = 0
    for pid in pids:
        for line in (_read(f"{proc_root}/{pid}/smaps_rollup") or "").splitlines():
            if line.startswith("Pss:"):
                total += int(line.split()[1]) * 1024
                break
    return total


def _find_hwmon(name: str, root: str = "/sys/class/hwmon") -> Path | None:
    try:
        entries = sorted(Path(root).iterdir())
    except OSError:
        return None
    for d in entries:
        if (_read(d / "name") or "").strip() == name:
            return d
    return None


def _rapl_dir(root: str = "/sys/class/powercap") -> Path | None:
    try:
        entries = sorted(Path(root).iterdir())
    except OSError:
        return None
    for d in entries:
        if (_read(d / "name") or "").strip() == "package-0" and _int(d / "energy_uj") is not None:
            return d
    return None


def proc_table(proc_root: str = "/proc") -> dict[int, tuple[str, int, int, int]]:
    """pid -> (comm, pgrp, utime+stime ticks, rss bytes) for every readable process."""
    out = {}
    try:
        names = os.listdir(proc_root)
    except OSError:
        return out
    for name in names:
        if not name.isdigit():
            continue
        try:  # os-level read: pathlib was most of this walk's cost (~650 files every 2 s)
            fd = os.open(f"{proc_root}/{name}/stat", os.O_RDONLY)
            try:
                stat = os.read(fd, 4096).decode(errors="replace")
            finally:
                os.close(fd)
        except OSError:
            continue
        if not stat:
            continue
        close = stat.rfind(")")
        rest = stat[close + 2:].split()
        try:
            out[int(name)] = (stat[stat.index("(") + 1:close], int(rest[2]),
                              int(rest[11]) + int(rest[12]), int(rest[21]) * _PAGE)
        except (ValueError, IndexError):
            continue
    return out


class CpuSampler:
    """Call sample() every interval; rates are deltas since the previous call."""

    def __init__(self, proc_root: str = "/proc", sys_root: str = "/sys"):
        self.proc_root = proc_root
        self.hwmon = (_find_hwmon("k10temp", f"{sys_root}/class/hwmon")
                      or _find_hwmon("coretemp", f"{sys_root}/class/hwmon"))  # Intel: "Package id 0"
        self.rapl = _rapl_dir(f"{sys_root}/class/powercap")
        self.cpufreq = Path(f"{sys_root}/devices/system/cpu")
        self.ncpu = os.cpu_count() or 1
        self._prev_stat: dict[str, tuple[int, int]] | None = None
        self._prev_energy: tuple[float, int] | None = None
        self._prev_procs: dict[int, int] = {}
        self._prev_t: float | None = None
        self._temp_inputs: dict[str, str] | None = None  # label -> tempN_input path

    def _temps(self) -> dict[str, float]:
        """Tctl / Package id 0 and Tccd* only. Labels are fixed, so they are read once;
        each coretemp input is an MSR read on its core, and reading all ~20 every
        sample woke every core for numbers nothing shows."""
        if self.hwmon is None:
            return {}
        if self._temp_inputs is None:
            self._temp_inputs = {}
            for label_file in sorted(self.hwmon.glob("temp*_label")):
                label = (_read(label_file) or "").strip()
                if label in ("Tctl", "Package id 0") or label.startswith("Tccd"):
                    self._temp_inputs[label] = str(label_file).replace("_label", "_input")
        out = {}
        for label, path in self._temp_inputs.items():
            milli = _int(path)
            if milli is not None:
                out[label] = round(milli / 1000, 1)
        return out

    def _power_w(self, now: float) -> float | None:
        if self.rapl is None:
            return None
        e = _int(self.rapl / "energy_uj")
        if e is None:
            return None
        prev, self._prev_energy = self._prev_energy, (now, e)
        if prev is None or now <= prev[0]:
            return None
        delta = e - prev[1]
        if delta < 0:  # counter wrapped
            delta += _int(self.rapl / "max_energy_range_uj") or 0
        return round(delta / 1e6 / (now - prev[0]), 1)

    def _freq_ghz(self) -> float | None:
        khz = [_int(self.cpufreq / f"cpu{i}/cpufreq/scaling_cur_freq") for i in range(self.ncpu)]
        khz = [k for k in khz if k]
        return round(max(khz) / 1e6, 2) if khz else None

    def sample(self) -> dict:
        now = time.monotonic()
        stat = parse_stat_cpus(_read(f"{self.proc_root}/stat") or "")
        prev, self._prev_stat = self._prev_stat, stat

        def busy(name: str) -> float | None:
            if not prev or name not in prev or name not in stat:
                return None
            db, dt = stat[name][0] - prev[name][0], stat[name][1] - prev[name][1]
            return round(100 * db / dt, 1) if dt > 0 else None

        mem = parse_meminfo(_read(f"{self.proc_root}/meminfo") or "")
        psi = parse_psi(_read(f"{self.proc_root}/pressure/memory") or "")
        swap_total, swap_free = mem.get("SwapTotal"), mem.get("SwapFree")
        load = (_read(f"{self.proc_root}/loadavg") or "").split()[:3]
        temps = self._temps()
        return {
            "busy_percent": busy("cpu"),
            "per_cpu": [busy(f"cpu{i}") for i in range(self.ncpu)],
            "freq_ghz": self._freq_ghz(),
            "tctl_c": temps.get("Tctl", temps.get("Package id 0")),
            "tccd_c": [v for k, v in sorted(temps.items()) if k.startswith("Tccd")],
            "power_w": self._power_w(now),
            "load": [float(x) for x in load] if len(load) == 3 else None,
            "mem_total": mem.get("MemTotal"),
            "mem_available": mem.get("MemAvailable"),
            "swap_total": swap_total,
            "swap_used": swap_total - swap_free if swap_total is not None and swap_free is not None else None,
            "psi_some": psi.get("some"),
            "psi_full": psi.get("full"),
            "ncpu": self.ncpu,
        }

    def processes(self) -> tuple[dict[int, dict], list[dict]]:
        """({pgrp: {cores, rss}}, [per-process rows]) since the previous call.

        cores = CPU seconds per wall second (1.0 = one thread busy)."""
        now = time.monotonic()
        table = proc_table(self.proc_root)
        dt = now - self._prev_t if self._prev_t is not None else None
        prev, self._prev_procs, self._prev_t = self._prev_procs, {p: v[2] for p, v in table.items()}, now
        groups: dict[int, dict] = {}
        rows = []
        for pid, (comm, pgrp, ticks, rss) in table.items():
            cores = ((ticks - prev[pid]) / _TICK / dt
                     if dt and pid in prev and ticks >= prev[pid] else 0.0)
            g = groups.setdefault(pgrp, {"cores": 0.0, "rss": 0})
            g["cores"] += cores
            g["rss"] += rss
            rows.append({"pid": pid, "name": comm, "pgrp": pgrp,
                         "cores": round(cores, 2), "rss": rss})
        return groups, rows


def cgroup_dir(pid: int, proc_root: str = "/proc",
               cgroup_root: str = "/sys/fs/cgroup") -> Path | None:
    """cgroup v2 directory of pid (a cpu-room job's own scope)."""
    text = _read(f"{proc_root}/{pid}/cgroup") or ""
    for line in text.splitlines():
        if line.startswith("0::"):
            d = Path(cgroup_root) / line[3:].lstrip("/")
            return d if d.is_dir() else None
    return None


def cgroup_usage(d: Path) -> tuple[float, int, int] | None:
    """(CPU seconds, peak memory bytes, memory bytes now) of every process in
    the cgroup, children that changed process group or session included."""
    stat = _read(d / "cpu.stat") or ""
    usec = next((int(line.split()[1]) for line in stat.splitlines()
                 if line.startswith("usage_usec ")), None)
    if usec is None:
        return None
    now = _int(d / "memory.current") or 0
    return usec / 1e6, _int(d / "memory.peak") or now, now


def cgroup_pids(d: Path) -> list[int]:
    return [int(x) for x in (_read(d / "cgroup.procs") or "").split()]


def igpu(sys_root: str = "/sys/class/drm", min_vram: int = 8 * _GIB) -> dict | None:
    """The small amdgpu (desktop iGPU): busy % and VRAM, for one info line."""
    try:
        cards = sorted(Path(sys_root).glob("card[0-9]"))
    except OSError:
        return None
    for card in cards:
        dev = card / "device"
        total = _int(dev / "mem_info_vram_total")
        if total is not None and total < min_vram:
            return {"card": card.name, "busy_percent": _int(dev / "gpu_busy_percent"),
                    "vram_used": _int(dev / "mem_info_vram_used"), "vram_total": total}
    return None
