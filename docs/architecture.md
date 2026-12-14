# GPU Waiting Room — architecture

Local GPU resource manager for the AMD Radeon RX 7900 XTX (RDNA3 / `gfx1100`, 24 GB).
AI agents, ComfyUI, batch pipelines and interactive workloads submit jobs to one
unified queue instead of competing for VRAM directly. See `docs/protocol.md`
for the wire contract.

## Design spine

- **Python stdlib only** at runtime: `asyncio` UDS server, `sqlite3` (WAL), `json`,
  `subprocess`. No third-party runtime deps. `pytest` is the only dev dep (`uv`).
- **Single active job** (plus leases, see below). Opportunistic concurrency is
  deferred until per-job VRAM history justifies it.
- **sysfs is the telemetry source.** The 7900 XTX is autodetected as the first
  `/sys/class/drm/card*/device/` whose `mem_info_vram_total` exceeds 8 GiB — never
  hardcode `card1` (rocm-smi numbers cards differently). Files read directly:
  `mem_info_vram_used`, `mem_info_vram_total`, `gpu_busy_percent`,
  `hwmon/hwmon*/temp1_input`, `hwmon/hwmon*/power1_average`. Reading costs
  microseconds; no subprocess per sample.
- **Cooperative enforcement.** `/dev/kfd` and render nodes are world-writable
  (mode 0666); no kernel-level gate exists, so the waiting room is an honest
  broker, not a wall. `GPU_WAITING_ROOM_JOB=<job_id>` is injected into job env so
  nested tools can detect they are already admitted and skip re-queueing.

## Layout

```text
src/gpuwaitingroom/
  config.py     paths, defaults, env overrides
  models.py     JobSpec / Job / Event dataclasses, state constants
  db.py         sqlite schema + accessors (WAL), flock daemon guard
  scheduler.py  pick_next(), aging, transition table
  runner.py     spawn / supervise / kill process group
  telemetry.py  sysfs sampler, baseline, kfd-holder scan, predict()
  procs.py      /proc fdinfo VRAM collector (Phase 6)
  protocol.py   NDJSON framing, client + server-side dispatch types
  daemon.py     asyncio main loop: UDS server + tick
  cli.py        gpu-wait subcommands; gpu-waitd entrypoint is daemon.py
systemd/gpu-waitd.service
plasmoid/       org.amarbaro.gpuwaitingroom Plasma 6 applet
tests/          pytest: unit + daemon integration
```

## Paths

| thing | path | override env |
|---|---|---|
| socket | `$XDG_RUNTIME_DIR/gpu-waiting-room.sock` (0600) | `GPUWR_SOCKET` |
| state dir | `$XDG_RUNTIME_DIR/gpu-waiting-room/state.json` (widget feed) | — (derived) |
| database | `~/.local/state/gpuwaitingroom/jobs.db` | `GPUWR_DB` |
| run dirs | `~/.local/state/gpuwaitingroom/runs/<job_id>/` | `GPUWR_RUNS` |

Run dirs hold `spec.json`, `stdout.log`, `stderr.log`, `result.json`. All on disk,
never tmpfs.

## Job lifecycle

States: `waiting → starting → running → reclaiming → succeeded | failed | cancelled`.

- `waiting → starting` admission; `starting → running` spawn; `starting → failed`
  spawn error.
- Leaving `running` always goes through `reclaiming`: normal exit (end state from
  exit code), timeout kill (`failed`, error `timeout`), user cancel
  (`cancelled`). The pending terminal state is persisted in `end_state` so a
  daemon crash mid-reclaim finalizes correctly on restart.
- Every move writes an `events` row.
- `cancel`: `waiting → cancelled` immediately; running → kill tree → `reclaiming`
  → `cancelled`.

### Crash recovery

On start the daemon inspects every job in `starting|running|reclaiming`:

- dead pgid → `failed`, error `daemon restart`;
- live pgid → supervision re-attached by polling `/proc/<pid>`; the job is never
  killed just because the daemon restarted. Exit status is unavailable for a
  re-attached job (the original parent is gone), so a clean disappearance without
  an `end_state`/timeout is finalized as `succeeded` with an event noting the
  status was unknown — the job ran its course while the daemon was down.
- `reclaiming` + `end_state` → reclaim finishes, then the persisted end state.

## Scheduling

- Effective priority `= priority + min(AGE_CAP=50, age_s // AGE_STEP_S=60)`.
  Highest runs first; ties → older job. A priority-0 job overtakes a steady
  stream of priority-49 jobs after ~50 minutes (starvation resolution).
- `pick_next()` admits only when nothing is `starting|running|reclaiming`.
- Extras (each a daemon concern): preemptible SIGSTOP/SIGCONT with a
  histogram fit check; deadline boost; dependencies (`after` / `after-success`);
  thermal hold; on-idle hook; dry-run admission.

### Robust scheduling (0.7.0)

- **`gpu-wait set JOB`** (`op: set`): `--shared/--no-shared`, `--preemptible/--no-preemptible`, `--priority`, `--vram`
  on a waiting job; only shared/preemptible on a running job (`--shared` first raises its declared VRAM to the measured
  peak). Persisted in the spec (`db.update_spec`), logged as an event, read by the next admission pass.
- **Kill-and-requeue preemption** (`_preempt_for_waiter`, runs when nothing can be admitted): a waiter that waited
  over `PREEMPT_WAIT_S` (600 s; `--preempt-wait`, env `GPUWR_PREEMPT_WAIT_S`) stops running `--preemptible` jobs when
  that lets it start. Qualifying waiters: any non-shared one, or a shared one whose base priority is above the
  victim's (aging does not count, or equal-priority jobs would take turns throwing work away). The victim gets `end_state=waiting`, SIGTERM, grace, SIGKILL on its group (`_kill`); after
  reclaim `_requeue` puts the SAME row back to `waiting` (same id and spec, `submitted_at` reset, `preemptions` + 1),
  so its `gpu-wait run`/`wait` keeps blocking and it restarts later. The waiter is `_owed` the slot (boost) so the
  victim cannot retake it. Never victims: pinned (timed/exclusive), SIGSTOPped, started under `PREEMPT_MIN_RUN_S` (300 s, `--preempt-min-run`) ago, `MAX_PREEMPTIONS` (3) times preempted.
  The older SIGSTOP/SIGCONT pause for a priority>=90 arrival (`_try_preempt`) stays and runs first. Cancel wins over
  a pending requeue. Jobs must skip finished outputs: a preempted run restarts from the top.
- **Low-use downgrade** (`_downgrade_low_use`): a running non-shared job under `LOW_USE_BUSY_PCT` (40 %) GPU busy for
  `LOW_USE_S` (300 s; `--low-use-s`, env `GPUWR_LOW_USE_S`) while jobs wait becomes shared, declared VRAM raised to
  its measured peak. A job is pinned (never downgraded, never preempted) when `exclusive` or `timed` is set, its
  label contains `timed`/`exclusive`, or its env has `GPUWR_EXCLUSIVE=1`.
- **`--exclusive`** (`GPU_WAIT_EXCLUSIVE=1` in the caller's env does the same): `exclusive` + `timed` in the spec; the
  daemon refuses it together with `--shared` or `--preemptible`. Nothing joins it (a non-shared job is never joined,
  `timed` blocks small joiners and cpu-room jobs); it may still start beside shared residents like any non-shared job.
- `gpu-wait list` shows a `FLG` column: `S` shared, `P` preemptible, `X` exclusive/timed.

## Runner

`subprocess.Popen(cmd, start_new_session=True)` → fresh process group
(`pgid == pid`), whole tree killable via `killpg`. Merged env:
`os.environ | DEFAULT_GPU_ENV | spec.env | {GPU_WAITING_ROOM_JOB: job_id}`.
`DEFAULT_GPU_ENV`: `HSA_OVERRIDE_GFX_VERSION=11.0.0`, `HIP_VISIBLE_DEVICES=0`,
`ROCR_VISIBLE_DEVICES=0`. `kill_tree(pgid, grace_s=10)`: SIGTERM group → wait →
SIGKILL → confirm nothing in `/proc/*/stat` carries the pgid (poll 5 s).

## Telemetry & hygiene

- The daemon samples every 2 s into a 5-minute ring buffer; per-job peak VRAM is
  recorded as the max `used − baseline` delta at job end.
- `baseline_used`: median of the first 10 idle samples at daemon start,
  re-measured after the queue has been idle > 60 s.
- Reclaim after tree death waits (up to 30 s) until `used ≤ baseline + 512 MiB`
  **and** no new `/dev/kfd` holder appears (pids that did not hold it at
  baseline). Timeout → warning event (leftover pids, VRAM delta) and the queue
  proceeds; `--strict-reclaim` turns the timeout into a hold.
- GPU use outside the queue is not a leftover: a new kfd holder with no job tag
  whose cgroup is neither the daemon's nor a `gwr-*.scope`, and VRAM growth of
  such processes since the baseline (DRM fdinfo), are ignored with an event.
  A job that moves a child to another cgroup and clears its environment is
  therefore not waited for.
- Thermal hold: no admission while edge temp ≥ threshold (default 90 °C).
- Admission deficit: if `estimated_vram_gb` is set and `total − used_now` is
  smaller, an `admitted_with_deficit` event is recorded and the job proceeds —
  informational until Phase 5 concurrency reads the history.

## Leases (warm services)

A `kind: lease` job occupies the slot without spawning a process. The holder
(adapter) heartbeats; the daemon revokes when heartbeats lapse past `ttl` or the
timeout expires. Revoke/release POST `/free` (`unload_models`, `free_memory`) to
ComfyUI-style targets (port 8188) before the reclaim check. `gpu-wait comfy run
workflow.json` acquires a lease, submits `/prompt`, polls `/history`, releases.

## Agent hook (optional)

`--cois-task ID` on submit: the daemon shells out to `cois task heartbeat` on
state changes and `cois task complete` on terminal states; the job's `result.json`
path is registered as the task artifact. The `cois` binary is optional: if it is
not installed, the failure is logged and the job is unaffected.

## Deferred

- **Phase 5 opportunistic concurrency**: gated on `admitted_with_deficit` +
  fingerprint history; never before that data exists.
- Hard `/dev/kfd` enforcement via cgroup device rules (needs a system scope).
