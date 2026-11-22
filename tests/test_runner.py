"""Runner tests: process groups, env merge, tree kill, SIGKILL escalation."""

from __future__ import annotations

import json
import os
import signal
import sys
import time

from gpuwaitingroom.models import JobSpec
from gpuwaitingroom import runner


def launch_spec(cmd, **kw) -> JobSpec:
    return JobSpec(cmd=cmd, **kw)


class TestLaunch:
    def test_new_session_env_and_exit_code(self, tmp_path):
        probe = (
            "import json, os; print(json.dumps({"
            "'sid': os.getsid(0), 'pid': os.getpid(), "
            "'gpu_job': os.environ.get('GPU_WAITING_ROOM_JOB'), "
            "'gfx': os.environ.get('HSA_OVERRIDE_GFX_VERSION'), "
            "'hip': os.environ.get('HIP_VISIBLE_DEVICES'), "
            "'custom': os.environ.get('CUSTOM_VAR')}))"
        )
        spec = launch_spec(
            [sys.executable, "-c", probe],
            env={"CUSTOM_VAR": "from-spec", "HIP_VISIBLE_DEVICES": "7"},
        )
        proc = runner.launch(spec, job_id="jobabc123", run_dir=tmp_path)
        code = proc.wait(timeout=10)
        assert code == 0
        data = json.loads((tmp_path / "stdout.log").read_text().strip())
        assert data["sid"] == proc.pid  # process-group leader
        assert data["pid"] == proc.pid
        assert data["gpu_job"] == "jobabc123"
        assert data["gfx"] == os.environ.get("HSA_OVERRIDE_GFX_VERSION")  # no longer forced (gfx1100 native)
        assert data["hip"] == "7"  # spec env beats DEFAULT_GPU_ENV
        assert data["custom"] == "from-spec"

    def test_stderr_log(self, tmp_path):
        spec = launch_spec([sys.executable, "-c", "import sys; print('boom', file=sys.stderr)"])
        proc = runner.launch(spec, job_id="j2", run_dir=tmp_path)
        proc.wait(timeout=10)
        assert "boom" in (tmp_path / "stderr.log").read_text()


class TestKillTree:
    def test_terml_kills_children(self, tmp_path):
        # bash spawns a grandchild sleep, prints its pid, then waits.
        spec = launch_spec(["bash", "-c", "sleep 100 & echo $!; wait"])
        proc = runner.launch(spec, job_id="j3", run_dir=tmp_path)
        assert runner.pgid_alive(proc.pid)
        # grandchild appears under the same group
        deadline = time.monotonic() + 5
        sleep_pid = None
        while time.monotonic() < deadline:
            text = (tmp_path / "stdout.log").read_text()
            if text.strip():
                sleep_pid = int(text.strip().splitlines()[-1])
                break
            time.sleep(0.05)
        assert sleep_pid
        assert sleep_pid in runner.pids_in_group(proc.pid)
        assert runner.pid_alive(sleep_pid)

        runner.stop_group(proc.pid, grace_s=2.0)
        proc.wait(timeout=10)  # reap the leader zombie; stop_group cannot
        assert not runner.pid_alive(sleep_pid)
        assert not runner.pgid_alive(proc.pid)
        assert runner.pids_in_group(proc.pid) == []

    def test_sigkill_escalation_when_sigterm_ignored(self, tmp_path):
        # python ignores SIGTERM; stop_group must escalate to SIGKILL.
        code = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(100)"
        spec = launch_spec([sys.executable, "-c", code])
        proc = runner.launch(spec, job_id="j4", run_dir=tmp_path)
        assert runner.pid_alive(proc.pid)
        t0 = time.monotonic()
        runner.stop_group(proc.pid, grace_s=0.3)
        proc.wait(timeout=10)  # reap the leader zombie; stop_group cannot
        assert not runner.pid_alive(proc.pid)
        assert not runner.pgid_alive(proc.pid)
        assert time.monotonic() - t0 < 10

    def test_stop_group_noop_when_dead(self, tmp_path):
        spec = launch_spec([sys.executable, "-c", "pass"])
        proc = runner.launch(spec, job_id="j5", run_dir=tmp_path)
        proc.wait(timeout=10)
        assert runner.stop_group(proc.pid, grace_s=0.2) == []

    def test_scan_is_best_effort(self):
        # pids_in_group on a pid that never existed must not raise.
        assert runner.pids_in_group(2**31 - 1) == []
        assert not runner.pgid_alive(2**31 - 1)
        assert not runner.pid_alive(2**31 - 1)
