#!/usr/bin/env python3
"""PreToolUse hook (Bash): deny bare GPU commands outside the waiting room (CLAUDE.md §17)."""
import json, os, re, sys

GPU = re.compile(r"(llama-server|llama-completion|llama-cli|torchrun|\bmax (serve|generate)\b"
                 r"|ComfyUI\S*/main\.py|comfy(ui)?\b.*main\.py|python[0-9.]*\s.*\btorch\b)", re.I)

def verdict(command: str, env=os.environ) -> str | None:
    if "gpu-wait run" in command or env.get("GPU_WAITING_ROOM_JOB"):
        return None
    if GPU.search(command):
        return "GPU work must go through the waiting room: gpu-wait run [--shared --vram GB] -- <cmd>"
    return None

if __name__ == "__main__":
    cmd = json.load(sys.stdin).get("tool_input", {}).get("command", "")
    msg = verdict(cmd)
    if msg:
        print(msg)
        sys.exit(2)
