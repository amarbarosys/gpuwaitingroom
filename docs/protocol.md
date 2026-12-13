# Wire protocol

Newline-delimited JSON over the Unix socket at
`$XDG_RUNTIME_DIR/gpu-waiting-room.sock` (override `GPUWR_SOCKET`). One
request per line: `{"op": ..., ...}`. Responses are single NDJSON lines
`{"ok": true, ...}` or `{"ok": false, "error": "..."}`, except `logs`
(streamed, `follow` keeps the connection open) which sends one line per
chunk plus a final `{"ok": true, "done": true}`.

A job's payload (returned by `submit`/`status`/`list`/`wait` under `job` or
inline) looks like:

```json
{
  "id": "...", "kind": "job", "state": "running",
  "priority": 0, "effective_priority": 3,
  "submitted_at": 0.0, "started_at": 0.0, "ended_at": null,
  "exit_code": null, "error": null,
  "pid": 1234, "pgid": 1234, "run_dir": "...",
  "estimated_vram_gb": null, "timeout_s": null, "deadline": null,
  "preemptible": false, "after": null, "client": "cli",
  "lease_holder": null, "cmd": "sleep 5",
  "peak_vram_gb": null, "wall_s": null
}
```

## `submit`

Request: `{"op": "submit", "spec": {...}}`.

`spec` fields (all optional except `cmd` for `kind: job`, or
`lease_holder`/`target_service` for `kind: lease`):

| field | type | meaning |
|---|---|---|
| `cmd` | `list[str]` | command and args (kind `job`) |
| `kind` | `"job" \| "lease"` | default `job` |
| `priority` | `int` (0-100) | base priority |
| `estimated_vram_gb` | `float` | declared VRAM; filled from fingerprint history when omitted |
| `timeout_s` | `float` | kill the tree after this many seconds running |
| `cwd` | `str` | working directory |
| `env` | `dict[str,str]` | extra env, wins over `DEFAULT_GPU_ENV` |
| `client` | `str` | free-form client tag, default `cli` |
| `preemptible`, `shared` (bool, co-run with other shared jobs when declared VRAM fits) | `bool` | may be SIGSTOPped by a priority>=90 arrival |
| `deadline` | `float` (epoch s) | effective priority jumps +10000 once time left <= predicted wall |
| `after` | `str` (job id) | wait until this job is terminal |
| `after_success` | `bool` | with `after`, fail this job if the parent didn't succeed |
| `cois_task` | `str` | optional external task id; the daemon runs `cois task heartbeat/complete` for it (missing binary is logged and ignored) |
| `lease_holder` / `target_service` / `heartbeat_ttl_s` | | lease fields (kind `lease`) |

Response: `{"ok": true, "job_id": "...", "state": "waiting"}`.

`spec` also takes `exclusive` (bool, with `timed`: a timed stint nothing joins, stops or downgrades; refused together
with `shared` or `preemptible`). The job payload carries `shared`, `preemptible`, `exclusive` and `preemptions`.

## `set`

Request: `{"op": "set", "job_id": "...", "shared"?: bool, "preemptible"?: bool, "priority"?: int, "vram"?: float, "client"?: str}`.
At least one field. A waiting job takes all four; a running job (kind job) only `shared` and `preemptible`; any other
state is refused. Persisted in the spec, logged as an event, honoured by the next admission pass.
Response: `{"ok": true, "job": {...payload}}`.

## `status`

Request: `{"op": "status", "job_id": "..."}`.
Response: `{"ok": true, "job": {...payload}, "events": [{"id", "ts", "state", "msg"}, ...last 5]}`.

## `list`

Request: `{"op": "list", "state": "waiting" | null}`.
Response: `{"ok": true, "jobs": [{...payload, "queue_position": int|null}], "queue_depth": int}`.
`queue_position` is only set for waiting jobs (0 = next to run).

## `cancel`

Request: `{"op": "cancel", "job_id": "..."}`.
Response: `{"ok": true, "job_id": "...", "state": "cancelled" | "cancelling"}`,
or `{"ok": true, "job_id": "...", "state": <terminal>, "already_terminal": true}`.

## `wait`

Request: `{"op": "wait", "job_id": "...", "timeout": float | null}`.
Blocks until the job reaches a terminal state (or `timeout` elapses).
Response: `{...payload, "ok": true, "result_json": "<path to result.json>"}`,
or `{"ok": false, "error": "wait timed out", "job_id": "..."}`.

## `logs`

Request: `{"op": "logs", "job_id": "...", "follow": bool, "tail": int}`.
Without `follow`: streams up to `tail` lines from `stdout.log`/`stderr.log`
then `{"ok": true, "done": true}`. With `follow`: streams new lines as they
arrive until the job goes terminal and both files are caught up, then
`{"ok": true, "done": true}`. A `follow` request for a job that is still queued
blocks until the job is admitted, then streams as above; if the job ends without
running (cancelled or failed while waiting) the stream is the single line
`{"ok": true, "done": true, "state": <terminal state>}`. Without `follow`,
`{"ok": false, "error": "no log output yet"}` while the job has no `run_dir`
(still queued, or ended unrun). Older daemons answer a queued `follow` with that
error too; the CLI then retries until the job is admitted or terminal.

## `gpu`

Request: `{"op": "gpu"}`.
Response:

```json
{
  "ok": true, "ts": 0.0,
  "vram_used": 0, "vram_total": 0, "busy_percent": 0,
  "temp_c": 0.0, "power_w": 0.0,
  "baseline_bytes": 0,
  "ring": [{"ts": 0.0, "used": 0}, ...up to RING_MINUTES of samples],
  "reclaim": {"active": false, "job_id": null, "leftovers": [],
             "vram_delta_gb": null, "hold": false},
  "thermal_hold": false
}
```

All telemetry fields are `null` when no card was detected (`--card-dir`
bogus, or no `/sys/class/drm/card*` over 8 GiB).

## `predict`

Dry-run admission estimate; request shape matches `submit` (`{"op":
"predict", "spec": {...}}`), validated the same way, but inserts no job row.

Response: `{"ok": true, "queue_position": int, "predicted_start_s": float, "predicted_vram_gb": float | null}`.

- `queue_position`: number of jobs (waiting ahead by effective priority, plus
  the running job if any) that would run before this one.
- `predicted_start_s`: sum of the predicted wall time of every job ahead
  (from fingerprint history, 0 for unknown commands) plus the running job's
  predicted remaining time.
- `predicted_vram_gb`: `spec.estimated_vram_gb` if given, else the
  fingerprint's predicted peak, else `null`.

## `stats`

Request: `{"op": "stats", "days": float (default 7), "limit": int (default 20)}`.
Response: totals over terminal jobs that ended in the window (`jobs`,
`succeeded`, `failed`, `cancelled`, `busy_s`, `median_queue_wait_s`) plus
`rows`: one entry per fingerprint (`cmd`, `client`, `runs`, `succeeded`,
`failed`, `cancelled`, `median_wall_s`, `total_wall_s`,
`median_peak_vram_gb`, `median_queue_wait_s`), sorted by `total_wall_s`.
Medians use succeeded runs only; queue wait is `started_at - submitted_at`.

## `version`

Request: `{"op": "version"}`. Response: `{"ok": true, "version": "0.1.0"}`.
`gpu` also returns `budget_bytes` and `declared_bytes`.
