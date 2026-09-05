"""Unit tests for telemetry.py: fake sysfs/proc trees, no real GPU required."""

from __future__ import annotations

import os
import time

import pytest

from gpuwaitingroom.db import DB, new_job_id
from gpuwaitingroom.models import FAILED, SUCCEEDED, WAITING, Job, JobSpec
from gpuwaitingroom.telemetry import (Sampler, detect_card_dir, fingerprint_of,
                                      kfd_holder_pids, median, predict_peak,
                                      predict_wall)


def _write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(content))


def make_fake_card(root, name, vram_total_bytes, vram_used=1_000_000, busy=7,
                    temp_milli=42_500, power_micro=195_000_000):
    device = root / name / "device"
    _write(device / "mem_info_vram_total", vram_total_bytes)
    _write(device / "mem_info_vram_used", vram_used)
    _write(device / "gpu_busy_percent", busy)
    _write(device / "hwmon" / "hwmon0" / "temp1_input", temp_milli)
    _write(device / "hwmon" / "hwmon0" / "power1_average", power_micro)
    return device


class TestDetectCardDir:
    def test_picks_the_big_card(self, tmp_path):
        make_fake_card(tmp_path, "card0", 512 * 1024 * 1024)
        big = make_fake_card(tmp_path, "card1", 25 * 1024**3)
        assert detect_card_dir(str(tmp_path)) == str(big)

    def test_no_match_returns_none(self, tmp_path):
        make_fake_card(tmp_path, "card0", 512 * 1024 * 1024)
        assert detect_card_dir(str(tmp_path)) is None

    def test_missing_root_returns_none(self, tmp_path):
        assert detect_card_dir(str(tmp_path / "nope")) is None


class TestSampler:
    def test_reads_units_correctly(self, tmp_path):
        device = make_fake_card(tmp_path, "card1", 25 * 1024**3,
                                 vram_used=123456, busy=42,
                                 temp_milli=42_500, power_micro=195_000_000)
        s = Sampler(str(device))
        assert not s.disabled
        out = s.sample()
        assert out["vram_used"] == 123456
        assert out["vram_total"] == 25 * 1024**3
        assert out["busy_percent"] == 42
        assert out["temp_milli"] == 42_500
        assert out["power_watts"] == 195.0

    def test_disabled_when_card_dir_is_none(self):
        s = Sampler(None)
        assert s.disabled
        out = s.sample()
        assert out == {
            "vram_used": None, "vram_total": None, "busy_percent": None,
            "temp_milli": None, "power_watts": None,
        }

    def test_missing_file_yields_none(self, tmp_path):
        device = tmp_path / "card1" / "device"
        device.mkdir(parents=True)
        s = Sampler(str(device))
        out = s.sample()
        assert out["vram_used"] is None
        assert out["temp_milli"] is None
        assert out["power_watts"] is None


class TestMedian:
    def test_odd(self):
        assert median([5, 1, 3]) == 3

    def test_even(self):
        assert median([1, 2, 3, 4]) == 2

    def test_single(self):
        assert median([7]) == 7


class TestKfdHolderPids:
    def test_exact_pid_set(self, tmp_path):
        proc = tmp_path / "proc"
        # pid 100: holds /dev/kfd directly
        (proc / "100" / "fd").mkdir(parents=True)
        os.symlink("/dev/kfd", proc / "100" / "fd" / "3")
        # pid 200: holds /dev/kfd via a differently-numbered fd
        (proc / "200" / "fd").mkdir(parents=True)
        os.symlink("/dev/null", proc / "200" / "fd" / "0")
        os.symlink("/dev/kfd", proc / "200" / "fd" / "7")
        # pid 300: holds nothing relevant
        (proc / "300" / "fd").mkdir(parents=True)
        os.symlink("/dev/null", proc / "300" / "fd" / "0")
        # non-numeric entries must be ignored
        (proc / "self").mkdir()

        assert kfd_holder_pids(str(proc)) == {100, 200}

    def test_no_crash_when_readlink_raises(self, tmp_path, monkeypatch):
        proc = tmp_path / "proc"
        (proc / "100" / "fd").mkdir(parents=True)
        os.symlink("/dev/kfd", proc / "100" / "fd" / "3")

        real_readlink = os.readlink
        calls = {"n": 0}

        def flaky_readlink(path, *a, **kw):
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("vanished")
            return real_readlink(path, *a, **kw)

        monkeypatch.setattr(os, "readlink", flaky_readlink)
        # Must not raise; result may or may not include 100 depending on ordering.
        kfd_holder_pids(str(proc))

    def test_missing_proc_root(self, tmp_path):
        assert kfd_holder_pids(str(tmp_path / "nope")) == set()


class TestFingerprintOf:
    def test_deterministic(self):
        a = fingerprint_of(["python", "run.py", "--x", "1"])
        b = fingerprint_of(["python", "run.py", "--x", "1"])
        assert a == b
        assert len(a) == 16

    def test_case_normalizes_to_same_hash(self):
        a = fingerprint_of(["Echo", "A B"])
        b = fingerprint_of(["echo", "a b"])
        assert a == b

    def test_quoting_prevents_arg_boundary_collision(self):
        # "a b" as one arg (needs quoting) must not collide with "a", "b" as
        # two separate args -- proper shlex quoting keeps the boundary.
        one_arg = fingerprint_of(["echo", "a b"])
        two_args = fingerprint_of(["echo", "a", "b"])
        assert one_arg != two_args

    def test_different_commands_differ(self):
        assert fingerprint_of(["echo", "a"]) != fingerprint_of(["echo", "b"])

    def test_empty_cmd(self):
        assert fingerprint_of([]) == ""


@pytest.fixture
def db(tmp_path):
    d = DB(tmp_path / "jobs.db")
    yield d
    d.close()


def make_job(**kw) -> Job:
    base = dict(id=new_job_id(), kind="job", state=WAITING, priority=0,
                submitted_at=time.time(), spec=JobSpec(cmd=["true"]))
    base.update(kw)
    return Job(**base)


class TestPredict:
    def test_empty_history(self, db):
        assert predict_peak(db, "nope") == (None, 0)
        assert predict_wall(db, "nope") is None

    def test_slack_math_and_run_counts(self, db):
        fp = "abc123"
        for peak, wall in [(2.0, 10.0), (4.0, 30.0), (1.0, 5.0)]:
            job = make_job(state=SUCCEEDED, fingerprint=fp, peak_vram_gb=peak,
                            wall_s=wall, ended_at=time.time())
            db.insert_job(job)
            db.update_job(job.id, state=job.state, fingerprint=fp,
                          peak_vram_gb=peak, wall_s=wall, ended_at=job.ended_at)
        # a row with peak_vram_gb=None must be ignored
        none_job = make_job(state=FAILED, fingerprint=fp, wall_s=99.0,
                            ended_at=time.time())
        db.insert_job(none_job)
        db.update_job(none_job.id, state=none_job.state, fingerprint=fp,
                      wall_s=99.0, ended_at=none_job.ended_at)
        # a WAITING row is excluded by the history query itself
        waiting_job = make_job(state=WAITING, fingerprint=fp)
        db.insert_job(waiting_job)

        peak, n = predict_peak(db, fp, slack=0.1)
        assert n == 3
        assert peak == pytest.approx(4.0 * 1.1)

        assert predict_wall(db, fp) == 30.0
