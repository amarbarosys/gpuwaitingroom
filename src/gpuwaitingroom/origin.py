"""Who launched a job, and a short human title for it.

`collect` runs in the client at submit time: the daemon never sees the
caller's env or process tree. `title` and `summary` run in the daemon when
rendering a job for the CLI and the widget.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
from pathlib import Path

_SHELLS = {"bash", "sh", "zsh", "fish", "dash"}
_INTERPRETERS = _SHELLS | {"python", "python3", "node", "env", "exec", "nohup",
                           "setsid", "timeout", "nice", "ionice", "stdbuf", "uv", "uvx"}
# shell lines that set things up rather than doing the work
_SHELL_KEYWORDS = {"do", "then", "else", "elif", "{", "!", "time"}  # prefix a command
_BLOCK_WORDS = {"for", "while", "until", "if", "case", "select", "done", "fi", "esac", "}"}
_SETUP_WORDS = _BLOCK_WORDS | {"set", "cd", "export", "trap", "source", ".", "mkdir", "rm", "echo",
                "git", "unset", "ulimit", "umask", "local", "declare"}


def _herdr(bin_path: str, *args: str) -> dict:
    out = subprocess.run([bin_path, *args], capture_output=True, text=True, timeout=2)
    return json.loads(out.stdout)["result"]


def _herdr_origin(env: dict[str, str]) -> dict | None:
    pane_id = env.get("HERDR_PANE_ID")
    if not pane_id:
        return None
    o = {"pane_id": pane_id, "tab_id": env.get("HERDR_TAB_ID"),
         "workspace_id": env.get("HERDR_WORKSPACE_ID")}
    bin_path = env.get("HERDR_BIN_PATH") or "herdr"
    try:
        pane = next((p for p in _herdr(bin_path, "pane", "list")["panes"]
                     if p.get("pane_id") == pane_id), {})
        ws = next((w for w in _herdr(bin_path, "workspace", "list")["workspaces"]
                   if w.get("workspace_id") == o["workspace_id"]), {})
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return {k: v for k, v in o.items() if v}  # ids only; names are a nicety
    o["workspace"] = ws.get("label")
    o["pane_title"] = pane.get("terminal_title_stripped")
    o["agent"] = pane.get("agent")
    session = pane.get("agent_session") or {}
    o["session"] = session.get("value")
    return {k: v for k, v in o.items() if v}


def _repo(cwd: str) -> str | None:
    p = Path(cwd)
    for d in (p, *p.parents):
        if (d / ".git").exists():
            return d.name
    return None


def _comm(pid: int) -> tuple[str, int] | None:
    """(comm, ppid) of pid, or None when it is gone."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(errors="ignore")
    except OSError:
        return None
    close = stat.rfind(")")
    try:
        return stat[stat.index("(") + 1:close], int(stat[close + 2:].split()[1])
    except (ValueError, IndexError):
        return None


_AGENTS = {"claude", "codex", "gemini", "opencode", "aider", "pi", "goose"}


def _stat(pid: int, proc_root: str = "/proc") -> tuple[str, list[str]] | None:
    """(comm, fields after comm) of pid, or None when it is gone."""
    try:
        stat = Path(f"{proc_root}/{pid}/stat").read_text(errors="ignore")
    except OSError:
        return None
    close = stat.rfind(")")
    return stat[stat.index("(") + 1:close], stat[close + 2:].split()


RUN_CLIENT = "gpu-wait run"  # owners[] entry of the client that owns its job


def owner(pid: int, what: str | None = None, proc_root: str = "/proc") -> dict | None:
    """{pid, start, what}: start (clock ticks since boot) tells a recycled pid apart."""
    st = _stat(pid, proc_root)
    if st is None or len(st[1]) < 20:
        return None
    return {"pid": pid, "start": int(st[1][19]), "what": what or st[0]}


def alive(o: dict, proc_root: str = "/proc") -> bool:
    st = _stat(o["pid"], proc_root)
    return st is not None and len(st[1]) > 19 and st[1][0] != "Z" and int(st[1][19]) == o["start"]


def owners(pid: int, proc_root: str = "/proc") -> list[dict]:
    """The long-lived processes a submission belongs to, walking up from pid:
    the nearest agent (claude, codex, ...) and the session leader of the
    nearest terminal (the pane's or window's shell). An agent's Bash call is a
    transient setsid shell, so neither the caller nor its session would do.
    A job submitted from cron or a unit has neither: nothing to watch."""
    out: list[dict] = []
    agent = tty = None
    for _ in range(12):
        st = _stat(pid, proc_root)
        if st is None or pid <= 1:
            break
        comm, f = st
        if agent is None and comm in _AGENTS:
            agent = owner(pid, comm, proc_root)
        if tty is None and len(f) > 4 and f[4] != "0":
            tty = owner(int(f[3]), None, proc_root)  # its session leader
        pid = int(f[1])
    for o in (agent, tty):
        if o and all(o["pid"] != x["pid"] for x in out):
            out.append(o)
    return out


def _parents(pid: int, n: int = 4) -> list[str]:
    out = []
    while pid > 1 and len(out) < n:
        c = _comm(pid)
        if c is None:
            break
        out.append(c[0])
        pid = c[1]
    return out


def collect(cwd: str, env: dict[str, str] | None = None) -> dict:
    """Everything knowable about the caller; absent pieces are left out."""
    env = dict(os.environ) if env is None else env
    o: dict = {}
    herdr = _herdr_origin(env)
    if herdr:
        o["herdr"] = herdr
    agent = (herdr or {}).get("agent") or env.get("AI_AGENT")
    if agent:
        o["agent"] = agent.split("_")[0]
    if env.get("CLAUDE_CODE_SESSION_ID"):
        o["claude_session"] = env["CLAUDE_CODE_SESSION_ID"]
    repo = _repo(cwd)
    if repo:
        o["repo"] = repo
    o["parents"] = _parents(os.getppid())
    owned = owners(os.getppid())
    if owned:
        o["owners"] = owned
    try:
        o["tty"] = os.ttyname(0)
    except OSError:
        pass
    return o


def summary(origin: dict | None) -> str:
    """"blender · codex · Begin R2 asset work" (herdr), else the parent chain."""
    origin = origin or {}
    h = origin.get("herdr") or {}
    if h:
        parts = [h.get("workspace") or h.get("pane_id"), origin.get("agent"), h.get("pane_title")]
    else:
        parts = [origin.get("agent"), " < ".join(origin.get("parents") or [])]
    return " · ".join(p for p in parts if p)


def _commands(line: str) -> list[list[str]]:
    """One shell line -> its commands as word lists, split at ; && || | (quote-aware)."""
    line = re.sub(r"\$\([^()]*\)|`[^`]*`", "SUBST", line)  # $(...) is not a command of its own here
    lex = shlex.shlex(line, posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    lex.commenters = "#"
    out: list[list[str]] = [[]]
    try:
        for tok in lex:
            if tok and set(tok) <= set(";&|()"):
                out.append([])
            else:
                out[-1].append(tok)
    except ValueError:  # unbalanced quote: fall back to whitespace
        return [line.split()]
    return [c for c in out if c]


def _work_line(script: str) -> list[str]:
    """First command of a `bash -c` body that does the work, as words."""
    for raw in script.splitlines():
        for words in _commands(raw.strip()):
            while words and (words[0] in _SHELL_KEYWORDS
                             or "=" in words[0] and not words[0].startswith(("-", "="))):
                words = words[1:]  # VAR=value prefixes, `do`, `then`
            if words and words[0] not in _SETUP_WORDS:
                return words
    return []


def _clip(s: str, width: int) -> str:
    return s if len(s) <= width else s[:width - 1] + "\u2026"


def title(cmd: list[str], label: str | None = None, width: int = 48) -> str:
    """Short human name: the label, else the command stripped of env
    prefixes, shell wrappers and interpreters, paths reduced to basenames."""
    if label:
        return _clip(label, width)
    words = list(cmd)
    for _ in range(4):  # unwrap nested wrappers (env ... bash -lc '...')
        while words and ("=" in words[0] and not words[0].startswith("-")):
            words = words[1:]
        if not words:
            break
        head = os.path.basename(words[0])
        if head in _SHELLS and len(words) >= 3 and words[1].startswith("-") and "c" in words[1]:
            words = _work_line(words[2])
        elif head in _INTERPRETERS and "-c" in words[1:3]:
            return _clip(f"{head} -c", width)
        elif head in _INTERPRETERS and len(words) > 1:
            rest = words[1:]
            if head in ("uv", "uvx") and rest and rest[0] == "run":
                rest = rest[1:]
            while rest and rest[0].startswith("-"):
                rest = rest[1:]
            if head == "timeout" and rest:
                rest = rest[1:]  # the duration
            words = rest
        else:
            break
    keep = [os.path.basename(w.rstrip("/")) or w for w in words
            if not w.startswith("-") and not w.startswith(">")][:3]
    return _clip(" ".join(keep) or " ".join(cmd), width)
