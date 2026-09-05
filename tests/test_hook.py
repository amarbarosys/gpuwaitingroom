import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location("hook", Path(__file__).parent.parent / "tools" / "gpu-guard-hook.py")
hook = importlib.util.module_from_spec(spec); spec.loader.exec_module(hook)


def test_bare_gpu_commands_denied():
    assert hook.verdict("llama-server -m x.gguf", env={})
    assert hook.verdict("python -c 'import torch'", env={})
    assert hook.verdict("cd ~/Projects/ComfyUI && python main.py", env={})


def test_wrapped_or_admitted_allowed():
    assert hook.verdict("gpu-wait run -- llama-server -m x.gguf", env={}) is None
    assert hook.verdict("llama-server -m x.gguf", env={"GPU_WAITING_ROOM_JOB": "abc"}) is None
    assert hook.verdict("ls -la", env={}) is None
