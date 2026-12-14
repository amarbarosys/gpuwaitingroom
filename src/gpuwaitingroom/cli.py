"""`gpu-wait` / `cpu-wait` command line client: one daemon, two rooms.

`cpu-wait` is the same CLI with the cpu room as default for submit, run,
list, hold, release and stats.

Note: `logs`/follow live-printing needs chunks handed to the caller as they
arrive; `protocol.Client.stream` only returns once the whole NDJSON stream is
done, so this module talks the same wire framing directly via `_iter_stream`
instead of reusing that method.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import sys
import time
from datetime import datetime

from gpuwaitingroom import config, origin, progress, telemetry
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
        "room": args.room,
    }
    if args.cores is not None:
        spec["cores"] = args.cores
    if args.mem is not None:
        spec["mem_gb"] = args.mem
    if args.vram is not None:
        spec["estimated_vram_gb"] = args.vram
    if args.timeout is not None:
        spec["timeout_s"] = args.timeout
    spec["cwd"] = args.cwd or os.getcwd()
    spec["origin"] = origin.collect(spec["cwd"])
    if args.command == "run":  # `run` owns its job: its own death orphans the job
        me = origin.owner(os.getpid(), origin.RUN_CLIENT)
        if me:
            spec["origin"]["owners"] = [me, *spec["origin"].get("owners", [])]
    if args.label:
        spec["label"] = args.label
    if args.env:
        spec["env"] = _parse_env_args(args.env)
    if args.preemptible:
        spec["preemptible"] = True
    if args.shared:
        spec["shared"] = True
    if getattr(args, "timed", False):
        spec["timed"] = True
    if getattr(args, "exclusive", False) or os.environ.get("GPU_WAIT_EXCLUSIVE") == "1":
        spec["exclusive"] = spec["timed"] = True
    if args.deadline is not None:
        spec["deadline"] = args.deadline
    if args.after:
        spec["after"] = args.after
    if args.after_success:
        spec["after_success"] = True
    if args.cois_task:
        spec["cois_task"] = args.cois_task
    if args.override:
        spec["override"] = args.override
    return spec


def wait_resilient(socket_path, job_id: str, retry_s: float = 1.0, report_s: float = 300.0) -> dict:
    """`wait` that outlives daemon restarts: the job keeps running while the
    socket is gone, so keep reconnecting until a terminal result arrives,
    saying so on stderr at the first failure and every report_s after."""
    lost = said = None
    while True:
        try:
            return Client(socket_path).request("wait", job_id=job_id)
        except (OSError, RPCError) as exc:
            if isinstance(exc, RPCError) and "connection closed" not in str(exc):
                raise
            now = time.monotonic()
            lost = lost or now
            if said is None or now - said >= report_s:
                said = now
                print(f"gpu-wait: daemon unreachable for {now - lost:.0f}s ({exc}); "
                      f"still waiting for job {job_id}", file=sys.stderr)
            time.sleep(retry_s)


def _follow_logs(socket_path, job_id: str, since_end: bool = False, offsets: dict | None = None):
    """Like `_iter_stream(..., "logs", follow=True)` but retries while the
    job is still queued (no run_dir yet -> daemon answers "no log output
    yet" instead of streaming)."""
    while True:
        try:
            yield from _iter_stream(socket_path, "logs", job_id=job_id, follow=True,
                                    since_end=since_end, offsets=offsets or {})
            return
        except RPCError as exc:
            if str(exc) != "no log output yet":
                raise
            # an older daemon answers this for a job that ended without ever running
            # (cancelled or failed while waiting); polling on would never end
            state = Client(socket_path).request("status", job_id=job_id)["job"]["state"]
            if state in TERMINAL_STATES:
                return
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


def _add_submit_args(sp: argparse.ArgumentParser, room: str) -> None:
    sp.add_argument("--room", choices=("gpu", "cpu"), default=room)
    sp.add_argument("--priority", type=int, default=0)
    sp.add_argument("--vram", type=float, default=None)
    sp.add_argument("--cores", type=float, default=None,
                    help="cpu room: threads to reserve, and the job's CPU cap (default 1)")
    sp.add_argument("--mem", "--ram", dest="mem", type=float, default=None, metavar="GB",
                    help="system RAM to reserve, and the job's memory cap (MemoryMax, no swap): "
                         "admitted only while that much RAM is free; cpu room default 1, "
                         "gpu room optional")
    sp.add_argument("--timeout", type=float, default=None)
    sp.add_argument("--cwd", default=None, help="working directory for the job (default: the caller's cwd)")
    sp.add_argument("--env", action="append", default=[])
    sp.add_argument("--preemptible", action="store_true")
    sp.add_argument("--shared", action="store_true",
                    help="co-run with other --shared jobs when declared VRAM fits (residents, leases)")
    sp.add_argument("--timed", action="store_true",
                    help="gpu job whose timing reads the host (per-token syncs): cpu-room jobs wait while it runs")
    sp.add_argument("--exclusive", action="store_true",
                    help="timed stint that needs the whole card for its full length: implies --timed; nothing joins it, "
                         "the daemon never preempts or downgrades it; cannot combine with --shared or --preemptible "
                         "(env GPU_WAIT_EXCLUSIVE=1 does the same)")
    sp.add_argument("--deadline", type=float, default=None)
    sp.add_argument("--after", default=None)
    sp.add_argument("--after-success", action="store_true")
    sp.add_argument("--cois-task", default=None)
    sp.add_argument("--override", default=None, metavar="LABEL",
                    help="submit even while the GPU is held; label recorded "
                         "in the queue listing")
    sp.add_argument("--label", default=None, help="short title shown instead of the command")
    sp.add_argument("--json", action="store_true")
    sp.add_argument("cmd", nargs=argparse.REMAINDER)


def build_parser(prog: str = "gpu-wait", room: str = "gpu") -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog=prog)
    sub = p.add_subparsers(dest="command", required=True)
    rooms = ("gpu", "cpu", "all")

    sp = sub.add_parser("submit")
    _add_submit_args(sp, room)
    sp.add_argument("--dry-run", action="store_true",
                    help="print the predicted queue position/start/VRAM; submit nothing")
    _add_submit_args(sub.add_parser("run"), room)

    sp = sub.add_parser("progress", help="inside a job: report how far along it is")
    sp.add_argument("value", help="3/10, 42%% or 0.42")
    sp.add_argument("--note", default=None)

    sp = sub.add_parser("status")
    sp.add_argument("job_id")
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("list")
    sp.add_argument("--state", choices=STATES, default=None)
    sp.add_argument("--all", action="store_true")
    sp.add_argument("--recent", type=int, nargs="?", const=20, default=None, metavar="N",
                    help="the N most recently finished jobs with their end cause (default 20)")
    sp.add_argument("--room", choices=rooms, default=room)
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("logs")
    sp.add_argument("job_id")
    sp.add_argument("-f", "--follow", action="store_true")
    sp.add_argument("--tail", type=int, default=100)
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("cancel")
    sp.add_argument("job_id")
    sp.add_argument("--json", action="store_true")

    for name in ("defer", "resume"):
        sp = sub.add_parser(name, help="hold one waiting job back from admission / let it compete again (until the daemon restarts)")
        sp.add_argument("job_id")
        sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("set", help="change flags of a waiting job (or --shared/--preemptible of a running one)",
                        description="Change a job in place; the next admission pass honours it. A waiting job takes "
                                    "every flag; a running job only --shared and --preemptible (--shared raises its "
                                    "declared VRAM to the measured peak). Logged as a job event.")
    sp.add_argument("job_id")
    sp.add_argument("--shared", action=argparse.BooleanOptionalAction, default=None,
                    help="may co-run with other shared jobs when declared VRAM fits")
    sp.add_argument("--preemptible", action=argparse.BooleanOptionalAction, default=None,
                    help="the daemon may stop it (SIGTERM) for a waiter and requeue it")
    sp.add_argument("--priority", type=int, default=None, help="base priority 0..100 (waiting job only)")
    sp.add_argument("--vram", type=float, default=None, metavar="GB",
                    help="declared VRAM in GB (waiting job only)")
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("wait")
    sp.add_argument("job_id")
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("version")
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("gpu")
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("cpu", help="CPU room telemetry: busy, clock, temps, package power, RAM")
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("hold", help="refuse new submissions until released")
    sp.add_argument("reason")
    sp.add_argument("--room", choices=rooms, default=room)
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("release", help="clear an active hold")
    sp.add_argument("--room", choices=rooms, default=room)
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("stats", help="usage summary of finished jobs")
    sp.add_argument("--days", type=float, default=7)
    sp.add_argument("--limit", type=int, default=20)
    sp.add_argument("--room", choices=rooms, default=room)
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
    # `run` owns its job: if this client goes away (Ctrl+C, kill, pane closed,
    # stdout gone) the job must not stay queued or keep running for nobody
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, _raise_client_exit)
    try:
        pos: dict = {}  # stream -> byte offset already written, so a broken stream resumes without loss
        for attempt in range(LOG_RESUMES + 1):
            try:
                for msg in _follow_logs(socket_path, job_id, since_end=bool(attempt and not pos), offsets=pos):
                    text = msg.get("text")
                    if text:
                        sys.stdout.write(text)
                        sys.stdout.flush()
                    if "stream" in msg:
                        pos[msg["stream"]] = msg["end"]
                break
            except BrokenPipeError:
                # keep the interpreter's exit flush from failing on the dead pipe
                os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
                raise ClientExit("stdout closed", 128 + signal.SIGPIPE) from None
            except (OSError, RPCError) as exc:
                # daemon restarted or the socket dropped; the job survives, so do we, and the log resumes
                print(f"gpu-wait: log stream lost ({exc}); resuming job {job_id}", file=sys.stderr)
                time.sleep(LOG_RESUME_S)
        result = wait_resilient(socket_path, job_id)
    except KeyboardInterrupt:
        return _cancel_owned(socket_path, job_id, ClientExit("SIGINT", 128 + signal.SIGINT, signal.SIGINT))
    except ClientExit as exc:
        return _cancel_owned(socket_path, job_id, exc)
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
        # Popen reports a job killed by signal N as -N; as a process status that is 256-N
        # (SIGTERM: 241), which no caller reads as a signal. Use the shell's 128+N.
        return 128 - exit_code if exit_code < 0 else exit_code
    return 0 if state == "succeeded" else 1


LOG_RESUMES, LOG_RESUME_S = 60, 1.0
TERMINAL_STATES = ("succeeded", "failed", "cancelled")
CANCEL_WAIT_S = 30.0  # a cancelled `run` waits this long for its job to end and the card to be reclaimed


class ClientExit(Exception):
    """This `run` client is going away; carries the exit code to use."""

    def __init__(self, why: str, code: int, signum: int | None = None):
        super().__init__(why)
        self.code = code
        self.signum = signum


def _raise_client_exit(signum, frame):
    raise ClientExit(signal.Signals(signum).name, 128 + signum, signum)


def _cancel_owned(socket_path, job_id: str, exc: ClientExit) -> int:
    """Cancel the job this client submitted; say so on stderr (stdout may be gone)."""
    signal.signal(signal.SIGTERM, signal.SIG_IGN)  # a second kill must not skip the cancel
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    who = f"{os.environ.get('GPUWR_CLIENT', 'cli')} run (client exited: {exc})"
    try:
        state = Client(socket_path).request("cancel", job_id=job_id, client=who)["state"]
        if state not in TERMINAL_STATES:
            # stay until the job is gone and its VRAM reclaimed: a unit stopped through this
            # client (systemctl stop) is then really stopped, and a restart is admitted at once
            try:
                state = Client(socket_path).request("wait", job_id=job_id, timeout=CANCEL_WAIT_S)["state"]
            except RPCError:
                pass  # wait timed out: report "cancelling"
        msg = f"gpu-wait: {exc}; job {job_id} {state}"
    except KeyboardInterrupt:
        msg = f"gpu-wait: {exc}; job {job_id} cancelling (interrupted)"
    except (OSError, RPCError) as err:
        msg = f"gpu-wait: {exc}; FAILED to cancel job {job_id} ({err}): gpu-wait cancel {job_id}"
    try:
        print(msg, file=sys.stderr)
        sys.stderr.flush()
    except OSError:
        pass
    if exc.signum is not None:
        # die by the signal itself: the caller sees 128+N either way, and systemd counts
        # SIGTERM/SIGINT/SIGHUP as a clean stop where exit status 143 left the unit "failed"
        signal.signal(exc.signum, signal.SIG_DFL)
        os.kill(os.getpid(), exc.signum)
    return exc.code


def cmd_status(client: Client, args: argparse.Namespace) -> int:
    resp = client.request("status", job_id=args.job_id)
    if args.json:
        print(json.dumps(resp, indent=2))
        return 0
    job, events = resp["job"], resp["events"]
    hold = resp.get("hold") or {}
    if hold.get("active"):
        print(f"hold:      {hold['reason']}")
    print(f"id:        {job['id']}")
    print(f"state:     {job['state']} ({job['room']} room)")
    print(f"priority:  {job['priority']} -> {job['effective_priority']}")
    print(f"flags:     {flags(job)}" + (f" (preempted {job['preemptions']}x)" if job.get("preemptions") else ""))
    print(f"title:     {job['title']}")
    if job.get("from"):
        print(f"from:      {job['from']}")
    print(f"cmd:       {job['cmd']}")
    print(f"cwd:       {job['cwd']}")
    print(f"submitted: {fmt_dt(job['submitted_at'])}")
    print(f"started:   {fmt_dt(job['started_at'])}")
    print(f"ended:     {fmt_dt(job['ended_at'])}")
    print(f"exit_code: {job['exit_code']}")
    if job.get("error"):
        print(f"error:     {job['error']}")
    if job.get("override"):
        print(f"override:  {job['override']}")
    print(f"run_dir:   {job['run_dir']}")
    if job.get("peak_vram_gb") is not None:
        print(f"peak_vram: {job['peak_vram_gb']:.2f} GB")
    if job.get("wall_s") is not None:
        print(f"wall:      {job['wall_s']:.1f}s")
    if job.get("cause"):
        print(f"cause:     {job['cause']}")
    if any(v is not None for v in (job.get("caps") or {}).values()):
        print(f"caps:      {telemetry.fmt_caps(job['caps'])}")
    if job.get("progress"):
        print(f"progress:  {fmt_progress(job['progress'])}")
    c = job.get("cpu") or {}
    if job["room"] == "cpu" or c.get("cpu_s"):
        decl = f"declared {job.get('cores') or 1:g} threads / {job.get('mem_gb') or 1:g} GB; " \
            if job["room"] == "cpu" else ""
        now = f"{c['cores_now']:.1f} threads now, " if c.get("cores_now") is not None else ""
        print(f"cpu:       {decl}{now}{(c.get('cpu_s') or 0) / 60:.1f} CPU-min, "
              f"peak RSS {c.get('peak_rss_gb') or 0:.2f} GB, ~{c.get('energy_wh') or 0:.2f} Wh")
    if job.get("mem_gb") is not None or c.get("rss_gb") is not None:
        pss = f", PSS {c['pss_gb']:.2f} GB" if c.get("pss_gb") is not None else ""
        cap = f" (declared and capped at {job['mem_gb']:g} GB)" if job.get("mem_gb") is not None else ""
        print(f"ram:       RSS {c.get('rss_gb') or 0:.2f} GB{pss}{cap}")
    if job.get("mean_busy_pct") is not None:
        streak = job.get("idle_streak_s")
        print(f"gpu busy:  {job['mean_busy_pct']:.0f}% mean, held idle {job['idle_s'] / 60:.1f} min"
              + (f" (idle now {streak / 60:.1f} min{', FLAGGED' if job.get('idle_flag') else ''})"
                 if streak else ""))
    if events:
        print("events:")
        for e in events:
            print(f"  {fmt_dt(e['ts'])}  {e['state']:<12}{e['msg']}")
    return 0


def cmd_list(client: Client, args: argparse.Namespace) -> int:
    req = {"state": args.state} if args.state else {}
    if not (args.state or args.all or args.recent is not None):
        # table and --json show only live rows: skip the history (--all for it)
        req["state"] = list(DEFAULT_LIST_STATES)
    if args.room != "all":
        req["room"] = args.room
    resp = client.request("list", **req)
    if args.json:
        print(json.dumps(resp, indent=2))
        return 0
    jobs = resp["jobs"]
    hold = resp.get("hold") or {}
    if hold.get("active"):
        print(f"HELD: {hold['reason']}")
    if resp.get("caps"):
        print(f"CAPS: {telemetry.fmt_caps(resp['caps'])}")
    if resp.get("memory"):
        print(fmt_memory(resp["memory"]))
    if args.recent is not None:
        return _print_recent(jobs, args.recent)
    if not args.state and not args.all:
        jobs = [j for j in jobs if j["state"] in DEFAULT_LIST_STATES]
    if not jobs:
        print("(no jobs)")
        return 0
    print(f"{'POS':>4} {'ID':<12} {'ROOM':<4} {'STATE':<16} {'PRIO':>9} {'FLG':<3} {'AGE':>8} "
          f"{'RAM GB':>9} {'TITLE':<32} FROM  (FLG: S shared, P preemptible, X exclusive)")
    for j in jobs:
        pos = j["queue_position"]
        prio = f"{j['priority']}->{j['effective_priority']}"
        state = j["state"] + (f" {j['progress']['frac']:.0%}" if j.get("progress") else "")
        where = j.get("from") or j["client"]
        if j.get("override"):
            where += f" [override: {j['override']}]"
        print(f"{pos if pos is not None else '-':>4} {j['id']:<12} {j['room']:<4} "
              f"{state:<16} {prio:>9} {flags(j):<3} {fmt_age(j['submitted_at']):>8} "
              f"{fmt_job_ram(j):>9} {j['title'][:32]:<32} {where}")
    return 0


def _gib(v) -> str:
    return "?" if v is None else f"{v / 1024**3:.1f}"


def fmt_memory(m: dict) -> str:
    """"VRAM 9.9/24.0 GiB · RAM 23.1/62.6 GiB (39.5 free) · swap 0.2/10.0 · PSI 0/0"."""
    used = (m["mem_total"] - m["mem_available"]) if m.get("mem_total") and m.get("mem_available") is not None else None
    psi = "?" if m.get("psi_some") is None else f"{m['psi_some']:g}/{m.get('psi_full') or 0:g}"
    free = f" ({m['ram_free_gb']:.1f} free for jobs)" if m.get("ram_free_gb") is not None else ""
    return (f"VRAM {_gib(m.get('vram_used'))}/{_gib(m.get('vram_total'))} GiB · "
            f"RAM {_gib(used)}/{_gib(m.get('mem_total'))} GiB{free} · "
            f"swap {_gib(m.get('swap_used'))}/{_gib(m.get('swap_total'))} · PSI some/full {psi}%")


def fmt_job_ram(j: dict) -> str:
    """RSS now (running) and the declared --mem: "12.3/40", "-/40", "12.3", "-"."""
    rss = (j.get("cpu") or {}).get("rss_gb")
    decl = j.get("mem_gb") or (1 if j.get("room") == "cpu" else None)
    now = "-" if rss is None else f"{rss:.1f}"
    return now if decl is None else f"{now}/{decl:g}"


def _fmt_causes(causes: dict) -> str:
    """"exit 3 (4.2 GPU-min), signal 2 (1.0)" ordered by GPU time lost."""
    items = sorted(causes.items(), key=lambda kv: -kv[1]["gpu_s"])
    return ", ".join(f"{c} {v['jobs']} ({v['gpu_s'] / 60:.1f} GPU-min)" for c, v in items)


def _print_recent(jobs: list[dict], n: int) -> int:
    done = sorted((j for j in jobs if j.get("ended_at") is not None
                   and j["state"] in ("succeeded", "failed", "cancelled")),
                  key=lambda j: j["ended_at"], reverse=True)[:n]
    if not done:
        print("(no finished jobs)")
        return 0
    causes: dict[str, dict] = {}
    for j in done:
        c = causes.setdefault(j.get("cause") or "-", {"jobs": 0, "gpu_s": 0.0})
        c["jobs"] += 1
        c["gpu_s"] += j["wall_s"] or 0
    lost = sum(j["wall_s"] or 0 for j in done if j["state"] != "succeeded")
    print(f"last {len(done)} finished: {_fmt_causes(causes)}; "
          f"{lost / 60:.1f} GPU-min lost in failed/cancelled")
    print(f"{'ID':<14} {'STATE':<10} {'CAUSE':<17} {'MIN':>6} {'ENDED':>8}  CMD")
    for j in done:
        mins = "-" if j["wall_s"] is None else f"{j['wall_s'] / 60:.1f}"
        detail = "" if j["state"] == "succeeded" or not j.get("error") else f"  [{j['error']}]"
        print(f"{j['id']:<14} {j['state']:<10} {j.get('cause') or '-':<17} {mins:>6} "
              f"{fmt_age(j['ended_at']):>8}  {j['title']}{detail}")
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


def cmd_defer(client: Client, args: argparse.Namespace) -> int:
    resp = client.request(args.command, job_id=args.job_id, client=os.environ.get("GPUWR_CLIENT", "cli"))
    print(json.dumps(resp, indent=2) if args.json else ("deferred" if resp["deferred"] else "resumed"))
    return 0


def flags(j: dict) -> str:
    """Compact flag column: S shared, P preemptible, X exclusive/timed; "-" for none."""
    return "".join(c for c, k in (("S", "shared"), ("P", "preemptible"), ("X", "exclusive")) if j.get(k)) or "-"


def cmd_set(client: Client, args: argparse.Namespace) -> int:
    req = {k: getattr(args, k) for k in ("shared", "preemptible", "priority", "vram") if getattr(args, k) is not None}
    if not req:
        print("gpu-wait set: nothing to set; give --shared/--no-shared, --preemptible/--no-preemptible, "
              "--priority or --vram", file=sys.stderr)
        return 2
    resp = client.request("set", job_id=args.job_id, client=os.environ.get("GPUWR_CLIENT", "cli"), **req)
    j = resp["job"]
    print(json.dumps(resp, indent=2) if args.json else
          f"{j['id']} {j['state']} flags {flags(j)} priority {j['priority']} vram {j['estimated_vram_gb']}")
    return 0


def cmd_cancel(client: Client, args: argparse.Namespace) -> int:
    resp = client.request("cancel", job_id=args.job_id,
                          client=os.environ.get("GPUWR_CLIENT", "cli"))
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
        return 0
    busy, temp, power = resp.get("busy_percent"), resp.get("temp_c"), resp.get("power_w")
    print(f"GPU busy {'?' if busy is None else busy}% · {'?' if temp is None else temp}°C · "
          f"{'?' if power is None else power} W"
          + (f" · HELD: {resp['hold']['reason']}" if (resp.get("hold") or {}).get("active") else "")
          + (" · THERMAL HOLD" if resp.get("thermal_hold") else ""))
    if resp.get("memory"):
        print(fmt_memory(resp["memory"]))
    for a in resp.get("alerts") or []:
        print(f"ALERT {a['title']}: {a['body']}")
    if resp.get("budget_bytes") is not None:
        print(f"shared budget {_gib(resp['budget_bytes'])} GiB, declared by running jobs "
              f"{_gib(resp.get('declared_bytes') or 0)} GiB")
    if (resp.get("reclaim") or {}).get("active"):
        r = resp["reclaim"]
        print(f"reclaiming {r['job_id']}: leftovers {r['leftovers']}, vram delta {r['vram_delta_gb']} GB")
    if resp.get("caps"):
        print(f"caps {telemetry.fmt_caps(resp['caps'])}")
    return 0


def cmd_cpu(client: Client, args: argparse.Namespace) -> int:
    r = client.request("cpu")
    if args.json:
        print(json.dumps(r, indent=2))
        return 0

    def num(v, fmt):
        return "?" if v is None else format(v, fmt)
    gib = 1024**3
    used = (r["mem_total"] - r["mem_available"]) / gib if r.get("mem_total") and r.get("mem_available") else None
    print(f"CPU {num(r.get('busy_percent'), '.0f')}% · {num(r.get('freq_ghz'), '.2f')} GHz · "
          f"Tctl {num(r.get('tctl_c'), '.0f')}°C"
          + "".join(f" · Tccd{i + 1} {t:.0f}°C" for i, t in enumerate(r.get("tccd_c") or []))
          + f" · {num(r.get('power_w'), '.0f')} W · load "
          + " ".join(num(x, ".2f") for x in (r.get("load") or [None] * 3)))
    per = r.get("per_cpu") or []
    print("threads " + " ".join(num(b, "3.0f") for b in per))
    print(f"RAM {num(used, '.1f')} / {num((r.get('mem_total') or 0) / gib or None, '.1f')} GiB · "
          f"room declared {r['declared_cores']:g}/{r['budget_cores']:g} threads, "
          f"{r['declared_mem_gb']:g}/{r['budget_mem_gb']:g} GB")
    if r.get("igpu"):
        g = r["igpu"]
        print(f"iGPU {g['card']} {num(g.get('busy_percent'), '.0f')}% · "
              f"{num((g.get('vram_used') or 0) / gib, '.2f')}/{num(g['vram_total'] / gib, '.1f')} GiB")
    return 0


def cmd_hold(client: Client, args: argparse.Namespace) -> int:
    resp = client.request("hold", reason=args.reason, room=args.room)
    if args.json:
        print(json.dumps(resp, indent=2))
    else:
        print(f"held {'+'.join(resp['rooms'])}: {resp['reason']}")
    return 0


def cmd_release(client: Client, args: argparse.Namespace) -> int:
    resp = client.request("release", room=args.room)
    if args.json:
        print(json.dumps(resp, indent=2))
    else:
        print(f"released: {resp['reason']}" if resp["was_held"] else "not held")
    return 0


def fmt_progress(p: dict) -> str:
    """"62% ~6m left (history)"; a timeout bound never claims an ETA."""
    out = f"{p['frac']:.0%}"
    if p.get("eta_s") is not None:
        out += f" ~{fmt_s(p['eta_s'])} left"
    out += f" ({'upper bound: timeout' if p['source'] == 'timeout' else p['source']})"
    if p.get("note"):
        out += f" {p['note']}"
    return out


def cmd_progress(args: argparse.Namespace) -> int:
    path = os.environ.get("GPU_WAITING_ROOM_PROGRESS")
    if not path:
        print("gpu-wait progress: not inside a gpu-wait job "
              "(GPU_WAITING_ROOM_PROGRESS unset)", file=sys.stderr)
        return 1
    line = args.value + (f" {args.note}" if args.note else "")
    if progress.parse(line) is None:
        print(f"gpu-wait progress: cannot read {args.value!r} (want 3/10, 42% or 0.42)",
              file=sys.stderr)
        return 2
    with open(path, "w") as f:
        f.write(line + "\n")
    return 0


def fmt_s(x: float | None) -> str:
    return "-" if x is None else f"{x:.0f}s" if x < 600 else f"{x / 60:.0f}m"


def cmd_stats(client: Client, args: argparse.Namespace) -> int:
    resp = client.request("stats", days=args.days, limit=args.limit,
                          **({} if args.room == "all" else {"room": args.room}))
    if args.json:
        print(json.dumps(resp, indent=2))
        return 0
    print(f"last {resp['days']:.0f}d: {resp['jobs']} jobs "
          f"({resp['succeeded']} ok / {resp['failed']} failed / "
          f"{resp['cancelled']} cancelled), gpu busy {fmt_s(resp['busy_s'])}, "
          f"median queue wait {fmt_s(resp['median_queue_wait_s'])}")
    if resp.get("causes"):
        print(f"causes: {_fmt_causes(resp['causes'])}; "
              f"{resp['lost_s'] / 60:.1f} GPU-min lost in failed/cancelled")
    if not resp["rows"]:
        return 0
    print(f"{'RUNS':>4} {'OK':>3} {'FAIL':>4} {'WALL~':>6} {'TOTAL':>6} "
          f"{'VRAM~':>5} {'WAIT~':>6} {'REPO':<14} CMD")
    for r in resp["rows"]:
        vram = "-" if r["median_peak_vram_gb"] is None else f"{r['median_peak_vram_gb']:.1f}"
        print(f"{r['runs']:>4} {r['succeeded']:>3} {r['failed']:>4} "
              f"{fmt_s(r['median_wall_s']):>6} {fmt_s(r['total_wall_s']):>6} "
              f"{vram:>5} {fmt_s(r['median_queue_wait_s']):>6} "
              f"{(r['repo'] or '-')[:14]:<14} {r['title']}")
    return 0


def main_cpu(argv: list[str] | None = None) -> int:
    return main(argv, prog="cpu-wait", room="cpu")


def main(argv: list[str] | None = None, prog: str = "gpu-wait", room: str = "gpu") -> int:
    args = build_parser(prog, room).parse_args(argv)
    if args.command == "progress":
        return cmd_progress(args)  # a file write; needs no daemon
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
        if args.command in ("defer", "resume"):
            return cmd_defer(client, args)
        if args.command == "set":
            return cmd_set(client, args)
        if args.command == "wait":
            return cmd_wait(client, args)
        if args.command == "version":
            return cmd_version(client, args)
        if args.command == "gpu":
            return cmd_gpu(client, args)
        if args.command == "cpu":
            return cmd_cpu(client, args)
        if args.command == "stats":
            return cmd_stats(client, args)
        if args.command == "hold":
            return cmd_hold(client, args)
        if args.command == "release":
            return cmd_release(client, args)
        return 1
    except RPCError as exc:
        print(f"{prog}: {exc}", file=sys.stderr)
        return 1
    except (ConnectionRefusedError, FileNotFoundError):
        print(f"gpu-wait: daemon not reachable at {socket_path}; "
              f"start it with: systemctl --user start gpu-waitd", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
