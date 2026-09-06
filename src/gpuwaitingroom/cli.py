"""`gpu-wait` command line client.

Note: `logs`/follow live-printing needs chunks handed to the caller as they
arrive; `protocol.Client.stream` only returns once the whole NDJSON stream is
done, so this module talks the same wire framing directly via `_iter_stream`
instead of reusing that method.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import time
from datetime import datetime

from gpuwaitingroom import config
from gpuwaitingroom.protocol import Client, RPCError, encode

STATES = ("waiting", "running", "succeeded", "failed", "cancelled", "reclaiming")
DEFAULT_LIST_STATES = ("waiting", "running", "reclaiming")


def fmt_age(ts: float | None) -> str:
    if ts is None:
        return "-"
    s = max(0, int(time.time() - ts))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    if h:
        return f"{h}h{m}m{sec}s"
    if m:
        return f"{m}m{sec}s"
    return f"{sec}s"


def fmt_dt(ts: float | None) -> str:
    if ts is None:
        return "-"
    return datetime.fromtimestamp(ts).isoformat(sep=" ", timespec="seconds")


def _parse_env_args(pairs: list[str]) -> dict[str, str]:
    env = {}
    for p in pairs:
        if "=" not in p:
            raise SystemExit(f"gpu-wait: invalid --env value {p!r} (expected K=V)")
        k, v = p.split("=", 1)
        env[k] = v
    return env


def _strip_cmd(raw: list[str]) -> list[str]:
    if raw and raw[0] == "--":
        return raw[1:]
    return raw


def _build_spec(args: argparse.Namespace) -> dict:
    spec: dict = {
        "cmd": args.cmd,
        "priority": args.priority,
        "client": os.environ.get("GPUWR_CLIENT", "cli"),
    }
    if args.vram is not None:
        spec["estimated_vram_gb"] = args.vram
    if args.timeout is not None:
        spec["timeout_s"] = args.timeout
    spec["cwd"] = args.cwd or os.getcwd()
    if args.env:
        spec["env"] = _parse_env_args(args.env)
    if args.preemptible:
        spec["preemptible"] = True
    if args.shared:
        spec["shared"] = True
    if args.deadline is not None:
        spec["deadline"] = args.deadline
    if args.after:
        spec["after"] = args.after
    if args.after_success:
        spec["after_success"] = True
    if args.cois_task:
        spec["cois_task"] = args.cois_task
    return spec


def wait_resilient(socket_path, job_id: str, retry_s: float = 1.0) -> dict:
    """`wait` that outlives daemon restarts: the job keeps running while the
    socket is gone, so keep reconnecting until a terminal result arrives."""
    while True:
        try:
            return Client(socket_path).request("wait", job_id=job_id)
        except (OSError, RPCError) as exc:
            if isinstance(exc, RPCError) and "connection closed" not in str(exc):
                raise
            time.sleep(retry_s)


def _follow_logs(socket_path, job_id: str, since_end: bool = False):
    """Like `_iter_stream(..., "logs", follow=True)` but retries while the
    job is still queued (no run_dir yet -> daemon answers "no log output
    yet" instead of streaming)."""
    while True:
        try:
            yield from _iter_stream(socket_path, "logs", job_id=job_id, follow=True,
                                    since_end=since_end)
            return
        except RPCError as exc:
            if str(exc) != "no log output yet":
                raise
            time.sleep(0.2)


def _iter_stream(socket_path, op: str, **kw):
    """Yield each NDJSON response dict as it arrives (true live streaming)."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.connect(str(socket_path))
    try:
        s.sendall(encode({"op": op, **kw}))
        f = s.makefile("rb")
        while True:
            line = f.readline()
            if not line:
                raise RPCError("connection closed")
            msg = json.loads(line)
            if not msg.get("ok"):
                raise RPCError(msg.get("error", "unknown error"))
            yield msg
            if msg.get("done"):
                return
    finally:
        s.close()


# ------------------------------------------------------------------ parser


def _add_submit_args(sp: argparse.ArgumentParser) -> None:
    sp.add_argument("--priority", type=int, default=0)
    sp.add_argument("--vram", type=float, default=None)
    sp.add_argument("--timeout", type=float, default=None)
    sp.add_argument("--cwd", default=None, help="working directory for the job (default: the caller's cwd)")
    sp.add_argument("--env", action="append", default=[])
    sp.add_argument("--preemptible", action="store_true")
    sp.add_argument("--shared", action="store_true",
                    help="co-run with other --shared jobs when declared VRAM fits (residents, leases)")
    sp.add_argument("--deadline", type=float, default=None)
    sp.add_argument("--after", default=None)
    sp.add_argument("--after-success", action="store_true")
    sp.add_argument("--cois-task", default=None)
    sp.add_argument("--json", action="store_true")
    sp.add_argument("cmd", nargs=argparse.REMAINDER)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="gpu-wait")
    sub = p.add_subparsers(dest="command", required=True)

    sp = sub.add_parser("submit")
    _add_submit_args(sp)
    sp.add_argument("--dry-run", action="store_true",
                    help="print the predicted queue position/start/VRAM; submit nothing")
    _add_submit_args(sub.add_parser("run"))

    sp = sub.add_parser("status")
    sp.add_argument("job_id")
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("list")
    sp.add_argument("--state", choices=STATES, default=None)
    sp.add_argument("--all", action="store_true")
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("logs")
    sp.add_argument("job_id")
    sp.add_argument("-f", "--follow", action="store_true")
    sp.add_argument("--tail", type=int, default=100)
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("cancel")
    sp.add_argument("job_id")
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("wait")
    sp.add_argument("job_id")
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("version")
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("gpu")
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("stats", help="usage summary of finished jobs")
    sp.add_argument("--days", type=float, default=7)
    sp.add_argument("--limit", type=int, default=20)
    sp.add_argument("--json", action="store_true")

    return p


# ------------------------------------------------------------------ commands


def cmd_submit(client: Client, args: argparse.Namespace) -> int:
    args.cmd = _strip_cmd(args.cmd)
    if getattr(args, "dry_run", False):
        resp = client.request("predict", spec=_build_spec(args))
        if args.json:
            print(json.dumps(resp, indent=2))
        else:
            print(f"queue_position: {resp['queue_position']}")
            print(f"predicted_start_s: {resp['predicted_start_s']:.1f}")
            print(f"predicted_vram_gb: {resp['predicted_vram_gb']}")
        return 0
    resp = client.request("submit", spec=_build_spec(args))
    if args.json:
        print(json.dumps(resp, indent=2))
    else:
        print(resp["job_id"])
    return 0


def cmd_run(client: Client, socket_path, args: argparse.Namespace) -> int:
    args.cmd = _strip_cmd(args.cmd)
    if os.environ.get("GPU_WAITING_ROOM_JOB"):
        env = dict(os.environ)
        if args.env:
            env.update(_parse_env_args(args.env))
        if args.cwd:
            try:
                os.chdir(args.cwd)
            except OSError as exc:
                print(f"gpu-wait: {exc}", file=sys.stderr)
                return 126
        try:
            os.execvpe(args.cmd[0], args.cmd, env)
        except OSError as exc:
            print(f"gpu-wait: {args.cmd[0]}: {exc}", file=sys.stderr)
            return 126

    resp = client.request("submit", spec=_build_spec(args))
    job_id = resp["job_id"]
    try:
        for msg in _follow_logs(socket_path, job_id):
            text = msg.get("text")
            if text:
                sys.stdout.write(text)
                sys.stdout.flush()
    except (OSError, RPCError) as exc:
        # daemon restarted under us; the job survives, so do we
        print(f"gpu-wait: log stream lost ({exc}); waiting for job {job_id}", file=sys.stderr)
    result = wait_resilient(socket_path, job_id)
    if args.json:
        print(json.dumps(result, indent=2))
    state = result.get("state")
    if state in ("failed", "cancelled"):
        err = result.get("error")
        msg = f"gpu-wait: job {job_id} {state}"
        if err:
            msg += f": {err}"
        print(msg, file=sys.stderr)
    exit_code = result.get("exit_code")
    if exit_code is not None:
        return exit_code
    return 0 if state == "succeeded" else 1


def cmd_status(client: Client, args: argparse.Namespace) -> int:
    resp = client.request("status", job_id=args.job_id)
    if args.json:
        print(json.dumps(resp, indent=2))
        return 0
    job, events = resp["job"], resp["events"]
    print(f"id:        {job['id']}")
    print(f"state:     {job['state']}")
    print(f"priority:  {job['priority']} -> {job['effective_priority']}")
    print(f"cmd:       {job['cmd']}")
    print(f"submitted: {fmt_dt(job['submitted_at'])}")
    print(f"started:   {fmt_dt(job['started_at'])}")
    print(f"ended:     {fmt_dt(job['ended_at'])}")
    print(f"exit_code: {job['exit_code']}")
    if job.get("error"):
        print(f"error:     {job['error']}")
    print(f"run_dir:   {job['run_dir']}")
    if job.get("peak_vram_gb") is not None:
        print(f"peak_vram: {job['peak_vram_gb']:.2f} GB")
    if job.get("wall_s") is not None:
        print(f"wall:      {job['wall_s']:.1f}s")
    if events:
        print("events:")
        for e in events:
            print(f"  {fmt_dt(e['ts'])}  {e['state']:<12}{e['msg']}")
    return 0


def cmd_list(client: Client, args: argparse.Namespace) -> int:
    resp = client.request("list", **({"state": args.state} if args.state else {}))
    if args.json:
        print(json.dumps(resp, indent=2))
        return 0
    jobs = resp["jobs"]
    if not args.state and not args.all:
        jobs = [j for j in jobs if j["state"] in DEFAULT_LIST_STATES]
    if not jobs:
        print("(no jobs)")
        return 0
    print(f"{'POS':>4} {'ID':<10} {'STATE':<11} {'PRIO':>9} {'KIND':<5} "
          f"{'AGE':>8} {'CLIENT':<8} CMD")
    for j in jobs:
        pos = j["queue_position"]
        prio = f"{j['priority']}->{j['effective_priority']}"
        cmd = (j.get("cmd") or "")[:60]
        print(f"{pos if pos is not None else '-':>4} {j['id']:<10} "
              f"{j['state']:<11} {prio:>9} {j['kind']:<5} "
              f"{fmt_age(j['submitted_at']):>8} {j['client']:<8} {cmd}")
    return 0


def cmd_logs(client: Client, socket_path, args: argparse.Namespace) -> int:
    stream = (_follow_logs(socket_path, args.job_id, since_end=True) if args.follow else
              _iter_stream(socket_path, "logs", job_id=args.job_id, tail=args.tail))
    for msg in stream:
        if msg.get("done"):
            break
        if args.json:
            print(json.dumps(msg))
        else:
            text = msg.get("text")
            if text:
                sys.stdout.write(text)
                sys.stdout.flush()
    return 0


def cmd_cancel(client: Client, args: argparse.Namespace) -> int:
    resp = client.request("cancel", job_id=args.job_id)
    if args.json:
        print(json.dumps(resp, indent=2))
    else:
        print(resp["state"])
    return 0


def cmd_wait(client: Client, args: argparse.Namespace) -> int:
    resp = client.request("wait", job_id=args.job_id)
    if args.json:
        print(json.dumps(resp, indent=2))
        return 0
    parts = f"{args.job_id} {resp.get('state')}"
    started, ended = resp.get("started_at"), resp.get("ended_at")
    if started is not None and ended is not None:
        parts += f" in {ended - started:.1f}s"
    exit_code = resp.get("exit_code")
    if exit_code is not None:
        parts += f" (exit {exit_code})"
    print(parts)
    return 0


def cmd_version(client: Client, args: argparse.Namespace) -> int:
    resp = client.request("version")
    if args.json:
        print(json.dumps(resp, indent=2))
    else:
        print(resp["version"])
    return 0


def cmd_gpu(client: Client, args: argparse.Namespace) -> int:
    resp = client.request("gpu")
    if args.json:
        print(json.dumps(resp, indent=2))
    else:
        print(resp)
    return 0


def fmt_s(x: float | None) -> str:
    return "-" if x is None else f"{x:.0f}s" if x < 600 else f"{x / 60:.0f}m"


def _short_cmd(cmd: str | None, width: int = 70) -> str:
    """Basename every path token so the model/script name survives truncation."""
    toks = [t.rsplit("/", 1)[-1] if "/" in t else t for t in (cmd or "").split()]
    return " ".join(toks)[:width]


def cmd_stats(client: Client, args: argparse.Namespace) -> int:
    resp = client.request("stats", days=args.days, limit=args.limit)
    if args.json:
        print(json.dumps(resp, indent=2))
        return 0
    print(f"last {resp['days']:.0f}d: {resp['jobs']} jobs "
          f"({resp['succeeded']} ok / {resp['failed']} failed / "
          f"{resp['cancelled']} cancelled), gpu busy {fmt_s(resp['busy_s'])}, "
          f"median queue wait {fmt_s(resp['median_queue_wait_s'])}")
    if not resp["rows"]:
        return 0
    print(f"{'RUNS':>4} {'OK':>3} {'FAIL':>4} {'WALL~':>6} {'TOTAL':>6} "
          f"{'VRAM~':>5} {'WAIT~':>6} {'CLIENT':<8} CMD")
    for r in resp["rows"]:
        vram = "-" if r["median_peak_vram_gb"] is None else f"{r['median_peak_vram_gb']:.1f}"
        print(f"{r['runs']:>4} {r['succeeded']:>3} {r['failed']:>4} "
              f"{fmt_s(r['median_wall_s']):>6} {fmt_s(r['total_wall_s']):>6} "
              f"{vram:>5} {fmt_s(r['median_queue_wait_s']):>6} "
              f"{r['client'] or '-':<8} {_short_cmd(r['cmd'])}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    socket_path = config.default_socket()
    client = Client(socket_path)
    try:
        if args.command == "submit":
            return cmd_submit(client, args)
        if args.command == "run":
            return cmd_run(client, socket_path, args)
        if args.command == "status":
            return cmd_status(client, args)
        if args.command == "list":
            return cmd_list(client, args)
        if args.command == "logs":
            return cmd_logs(client, socket_path, args)
        if args.command == "cancel":
            return cmd_cancel(client, args)
        if args.command == "wait":
            return cmd_wait(client, args)
        if args.command == "version":
            return cmd_version(client, args)
        if args.command == "gpu":
            return cmd_gpu(client, args)
        if args.command == "stats":
            return cmd_stats(client, args)
        return 1
    except RPCError as exc:
        print(f"gpu-wait: {exc}", file=sys.stderr)
        return 1
    except (ConnectionRefusedError, FileNotFoundError):
        print(f"gpu-wait: daemon not reachable at {socket_path}; "
              f"start it with: systemctl --user start gpu-waitd", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
