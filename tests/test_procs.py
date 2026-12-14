"""Tests for procs.py against a fake /proc tree."""

from __future__ import annotations

import os

from gpuwaitingroom import procs


def _make_pid(tmp_path, pid, comm, argv, env_pairs, fd_targets, fdinfo_contents):
    pid_dir = tmp_path / str(pid)
    pid_dir.mkdir()
    (pid_dir / "comm").write_text(comm + "\n")
    (pid_dir / "cmdline").write_bytes(("\0".join(argv) + "\0").encode())
    env_bytes = b"".join(f"{k}={v}\0".encode() for k, v in env_pairs.items())
    (pid_dir / "environ").write_bytes(env_bytes)
    fd_dir = pid_dir / "fd"
    fd_dir.mkdir()
    for fd_num, target in fd_targets.items():
        os.symlink(target, fd_dir / str(fd_num))
    fdinfo_dir = pid_dir / "fdinfo"
    fdinfo_dir.mkdir()
    for fd_num, content in fdinfo_contents.items():
        (fdinfo_dir / str(fd_num)).write_text(content)
    return pid_dir


def _build_fake_proc(tmp_path):
    _make_pid(
        tmp_path,
        100,
        "python3",
        ["python3", "-m", "comfy", "main.py"],
        {"GPU_WAITING_ROOM_JOB": "abc123"},
        {0: "/dev/kfd"},
        {0: "drm-memory-vram: 4194304 KiB\n", 1: "drm-memory-vram1: 1024 KiB\n"},
    )
    _make_pid(
        tmp_path,
        200,
        "plasmashell",
        ["plasmashell"],
        {},
        {0: "/dev/dri/renderD128"},
        {0: "drm-memory-vram: 2048 KiB\n"},
    )
    _make_pid(
        tmp_path,
        300,
        "other",
        ["other"],
        {},
        {0: "/dev/null"},
        {0: "drm-memory-vram: 999 KiB\n"},
    )
    _make_pid(
        tmp_path,
        400,
        "idle",
        ["idle"],
        {},
        {0: "/dev/kfd"},
        {0: "some-other-key: 5 KiB\n"},
    )


def test_scan_collects_expected_pids_sorted_desc(tmp_path):
    _build_fake_proc(tmp_path)

    result = procs.scan(str(tmp_path))

    assert [p.pid for p in result] == [100, 200]

    comfy = result[0]
    assert comfy.comm == "python3"
    assert comfy.cmdline == "python3 -m comfy main.py"
    assert comfy.vram_kib == 4195328
    assert comfy.klass == "comfyui"
    assert comfy.job_id == "abc123"
    assert comfy.managed is True

    desktop = result[1]
    assert desktop.comm == "plasmashell"
    assert desktop.vram_kib == 2048
    assert desktop.klass == "desktop"
    assert desktop.job_id is None
    assert desktop.managed is False


def test_scan_excludes_non_gpu_fd_pid_even_with_stray_fdinfo(tmp_path):
    _build_fake_proc(tmp_path)

    result = procs.scan(str(tmp_path))

    assert 300 not in [p.pid for p in result]


def test_scan_excludes_gpu_fd_pid_with_zero_vram(tmp_path):
    _build_fake_proc(tmp_path)

    result = procs.scan(str(tmp_path))

    assert 400 not in [p.pid for p in result]


def test_scan_dedups_fds_sharing_a_drm_client_id(tmp_path):
    _make_pid(
        tmp_path,
        600,
        "python3",
        ["python3", "worker.py"],
        {},
        {0: "/dev/dri/renderD128", 1: "/dev/dri/renderD128"},
        {
            0: "drm-client-id:\t55\ndrm-memory-vram:\t3145728 KiB\n",
            1: "drm-client-id:\t55\ndrm-memory-vram:\t3145728 KiB\n",
        },
    )

    result = procs.scan(str(tmp_path))

    proc = next(p for p in result if p.pid == 600)
    assert proc.vram_kib == 3145728


def test_scan_robust_to_vanishing_fd(tmp_path, monkeypatch):
    _make_pid(
        tmp_path,
        500,
        "ghost",
        ["ghost"],
        {},
        {0: "/dev/kfd"},
        {0: "drm-memory-vram: 100 KiB\n"},
    )

    original_readlink = os.readlink
    calls = {"n": 0}

    def flaky_readlink(path, *args, **kwargs):
        if calls["n"] == 0:
            calls["n"] += 1
            raise FileNotFoundError("vanished mid-scan")
        return original_readlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "readlink", flaky_readlink)

    result = procs.scan(str(tmp_path))

    assert result == []


def test_classify_comfy_before_python_torch():
    assert procs.classify("python3", "python3 -m comfy main.py") == "comfyui"


def test_classify_python_torch():
    assert procs.classify("python3", "python3 train.py --use-torch") == "python-torch"


def test_classify_llama_server():
    assert procs.classify("llama-server", "llama-server --model foo.gguf") == "llama-server"


def test_classify_max_serve_requires_both_words():
    assert procs.classify("max", "max serve --model foo") == "max serve"
    assert procs.classify("max", "max build") == "other"


def test_classify_ollama():
    assert procs.classify("ollama", "ollama run llama3") == "ollama"


def test_classify_desktop_via_comm():
    assert procs.classify("kwin_wayland", "kwin_wayland --xwayland") == "desktop"


def test_classify_fallback_other():
    assert procs.classify("mystery", "mystery --flag") == "other"


def test_classify_case_insensitive():
    assert procs.classify("Python3", "PYTHON3 -m COMFY main.py") == "comfyui"
    assert procs.classify("LLAMA-SERVER", "LLAMA-SERVER") == "llama-server"


def test_scan_reports_gtt_separately(tmp_path):
    _make_pid(tmp_path, 42, "ghostty", ["ghostty"], {}, {0: "/dev/dri/renderD128"},
              {0: "drm-client-id: 7\ndrm-memory-vram: 1024 KiB\ndrm-memory-gtt: 512 KiB\n"})
    (info,) = procs.scan(str(tmp_path))
    assert (info.vram_kib, info.gtt_kib) == (1024, 512)


def test_display_only_client_is_desktop_and_compute_client_is_not(tmp_path):
    """A browser holds only a render node: desktop. An unknown program on /dev/kfd computes
    outside the queue: other."""
    _make_pid(tmp_path, 500, "firefox", ["firefox"], {}, {0: "/dev/dri/renderD128"},
              {0: "drm-memory-vram: 2048 KiB\ndrm-client-id: 1\n"})
    _make_pid(tmp_path, 600, "mytool", ["mytool"], {}, {0: "/dev/dri/renderD128", 1: "/dev/kfd"},
              {0: "drm-memory-vram: 4096 KiB\ndrm-client-id: 2\n"})
    by = {p.comm: p.klass for p in procs.scan(str(tmp_path))}
    assert by == {"firefox": "desktop", "mytool": "other"}
