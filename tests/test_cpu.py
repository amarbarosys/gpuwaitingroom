"""CPU sampler: temperature source on AMD (k10temp) and Intel (coretemp) hosts."""

from __future__ import annotations

from gpuwaitingroom.cpu import CpuSampler


def _hwmon(root, idx, name, temps):
    d = root / "class" / "hwmon" / f"hwmon{idx}"
    d.mkdir(parents=True)
    (d / "name").write_text(name + "\n")
    for n, (label, milli) in enumerate(temps, 1):
        (d / f"temp{n}_label").write_text(label + "\n")
        (d / f"temp{n}_input").write_text(f"{milli}\n")


def test_amd_k10temp(tmp_path):
    _hwmon(tmp_path, 0, "k10temp", [("Tctl", 61250), ("Tccd1", 55000)])
    temps = CpuSampler(sys_root=str(tmp_path))._temps()
    assert temps == {"Tctl": 61.2, "Tccd1": 55.0}


def test_intel_coretemp_package(tmp_path):
    _hwmon(tmp_path, 0, "nvme", [("Composite", 40000)])
    _hwmon(tmp_path, 1, "coretemp", [("Package id 0", 48000), ("Core 0", 45000), ("Core 8", 47000)])
    temps = CpuSampler(sys_root=str(tmp_path))._temps()
    assert temps == {"Package id 0": 48.0}  # per-core inputs are not read


def test_no_cpu_hwmon(tmp_path):
    _hwmon(tmp_path, 0, "nvme", [("Composite", 40000)])
    assert CpuSampler(sys_root=str(tmp_path))._temps() == {}
