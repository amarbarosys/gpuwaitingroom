---
name: gpuwaitingroom
description: Admission queue for local AMD GPU jobs. Use whenever a command opens the GPU (training, inference servers, ComfyUI, vaapi encodes, benchmarks) so agents and batch jobs queue for VRAM instead of racing; also for inspecting the queue, fixing a waiting job in place, room holds, and GPU usage stats. Not for CPU-only work.
---

# gpuwaitingroom (gpu-wait)

One local queue owns the GPU. Jobs declare VRAM and priority; the daemon admits
one job at a time (plus shared co-runners that fit under one VRAM budget),
streams logs, kills whole process groups on cancel, and waits for VRAM to be
reclaimed before admitting the next job. Enforcement is cooperative: any
process can still open the GPU directly, so queue discipline is the contract.

`README.md` has the full command table, `docs/architecture.md` the design,
`docs/protocol.md` the wire contract.

## When to use

- Any command that opens `/dev/kfd` or a render node: training, inference,
  ComfyUI, encodes, benchmarks, GPU test suites.
- A long-lived server (llama-server, ComfyUI): run it with `--shared`, an
  honest `--vram`, and no timeout.
- Who is using the GPU right now: `gpu-wait list`, `gpu-wait gpu`, `gpu-wait stats`.

Not for CPU-only work (never queue it), and not needed inside a job that is
already admitted: `GPU_WAITING_ROOM_JOB` is set there and a nested
`gpu-wait run` executes the command directly instead of re-queueing.

## Install from a clone

```sh
git clone https://github.com/amarbarosys/gpuwaitingroom && cd gpuwaitingroom
uv tool install .    # gpu-wait, gpu-waitd, cpu-wait onto PATH
mkdir -p ~/.config/systemd/user && cp systemd/gpu-waitd.service ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now gpu-waitd
```

Needs Linux, Python 3.11 or newer, [uv](https://docs.astral.sh/uv/), and an AMD
GPU visible under sysfs with more than 8 GiB VRAM (auto-detected; developed on
the Radeon RX 7900 XTX, RDNA3). Runtime dependencies: none beyond the Python
standard library. Copy or symlink `skills/gpuwaitingroom` into your agent
skills directory to use this skill. Optional: the KDE Plasma 6 widget in
`plasmoid/`.

## Core commands

- `gpu-wait run --timeout S -- CMD`: submit, stream logs, exit with the job code.
- `gpu-wait submit ... -- CMD`: submit only, prints the job id.
- `gpu-wait wait JOB`: block until terminal. `gpu-wait status JOB`: state and events.
- `gpu-wait list [--all]`: queue table; `--all` includes history.
- `gpu-wait logs JOB [-f]`: stdout/stderr of a job.
- `gpu-wait cancel JOB`: cancel a waiting job or kill a running one.
- `gpu-wait set JOB [--shared|--no-shared] [--preemptible|--no-preemptible] [--priority N] [--vram GB]`: fix flags in place.
- `gpu-wait progress 3/10`: report progress from inside a job (also `42%` or `0.42`, optional `--note`).
- `gpu-wait defer JOB` / `gpu-wait resume JOB`: hold a waiting job back / let it compete again.
- `gpu-wait hold [--room gpu|cpu|all] REASON` / `gpu-wait release`: refuse new submissions until released.
- `gpu-wait gpu`, `gpu-wait cpu`, `gpu-wait stats [--days 7]`, `gpu-wait version`.
- Every subcommand takes `--json`.

## Rules that matter

- Always pass `--timeout S` on batch jobs: a hung job holds the card. Servers get no timeout, `--shared`, and honest `--vram`.
- Declare honest `--vram GB` on every GPU job; shared packing and stats rely on it. Without it, a fingerprint-history peak or an 8 GB default is used.
- Urgent work: `--priority 90`. Long yielding batches: `--priority 0 --preemptible`, and make the job resumable.
- Whole card for a timed stint: `--exclusive` (implies `--timed`; never preempted, downgraded, or joined; refused together with `--shared` or `--preemptible`).
- Fix a waiting job with `gpu-wait set` instead of cancel plus resubmit; resubmitting throws away queue age.
- Jobs do not inherit your shell environment or stdin. Pass inputs with `--env K=V` (repeatable) and `--cwd DIR` (default: your cwd); put redirects inside the command.
- Cancel by job id first (`gpu-wait cancel JOB`); the daemon kills the whole process group, not just the wrapper.
- Make job scripts skip finished outputs: a preempted job restarts from the top under the same job id.

## Queue and preemption semantics

- Effective priority ages by +1 per minute of waiting, capped at +50; ties go to the older job.
- Shared jobs co-run while the sum of declared VRAM fits the budget (total minus baseline minus slack). A non-shared job may join running shared jobs, but nothing joins a non-shared job.
- Kill-and-requeue preemption: a waiter waiting over 10 minutes stops a `--preemptible` victim (at least 5 minutes runtime, at most 3 preemptions) and the victim keeps its job id, so its `run` or `wait` keeps blocking.
- A non-shared job under 40 percent GPU busy for 5 minutes while others wait is turned shared, declared VRAM raised to its measured peak. `--exclusive` and `--timed` jobs are pinned against both.
- Thermal hold: no admission while the GPU edge temperature is at or over the daemon threshold (default 90 C).

## Environment

| var | overrides |
|---|---|
| `GPUWR_SOCKET` | `$XDG_RUNTIME_DIR/gpu-waiting-room.sock` |
| `GPUWR_DB` | `~/.local/state/gpuwaitingroom/jobs.db` |
| `GPUWR_RUNS` | `~/.local/state/gpuwaitingroom/runs/` |
| `GPUWR_CLIENT` | client tag reported for CLI submissions |

Every job also gets `GPU_WAITING_ROOM_JOB` set to its id, plus
`HSA_OVERRIDE_GFX_VERSION=11.0.0`, `HIP_VISIBLE_DEVICES=0`, and
`ROCR_VISIBLE_DEVICES=0` (job `--env` wins over these defaults).

## Limits

- Developed and tested on single-card AMD Linux hosts; device 0 is the one used.
- Without a detected AMD card in sysfs, telemetry and VRAM-budget packing are unavailable; plain queueing still works.
- The optional `--cois-task` hook shells out to an external `cois` binary; if it is absent the failure is logged and the job is unaffected.
