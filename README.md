# gpu-waiting-room

Local GPU resource manager for the AMD Radeon RX 7900 XTX (RDNA3 / `gfx1100`,
24 GB). One admission queue instead of every AI agent, ComfyUI run, or batch
job racing for VRAM directly. See `docs/architecture.md` for the design and
`docs/protocol.md` for the wire contract.

Python stdlib only at runtime; `pytest` is the only dev dependency.

## Capabilities

| Capability | Command |
|---|---|
| Queue a job and stream it | `gpu-wait run --timeout S -- CMD` |
| Edit a waiting job's flags in place | `gpu-wait set JOB --shared --preemptible --priority N --vram GB` |
| Preemption by kill and requeue after a 10 min wait | `gpu-waitd --preempt-wait S` |
| Low-use exclusive job becomes shared | `gpu-waitd --low-use-s S` |
| Keep the whole card for a timed stint | `gpu-wait run --exclusive --timeout S -- CMD` |
| Queue view with S/P/X flags | `gpu-wait list` |

## Requirements

- Linux with an AMD GPU exposed through sysfs (the daemon auto-detects the first
  `/sys/class/drm/card*/device/` with more than 8 GiB VRAM; developed on the
  Radeon RX 7900 XTX, RDNA3 / `gfx1100`, 24 GB)
- Python 3.11+ and [uv](https://docs.astral.sh/uv/)
- Optional: KDE Plasma 6 for the panel widget (`plasmoid/`)

## Install

```sh
uv tool install .                                  # gpu-wait, gpu-waitd -> ~/.local/bin
mkdir -p ~/.config/systemd/user
cp systemd/gpu-waitd.service ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now gpu-waitd
kpackagetool6 -t Plasma/Applet -i plasmoid/         # org.amarbaro.gpuwaitingroom panel widget
```

The widget source is `plasmoid/` and nothing else: edit there, then `kpackagetool6 -t Plasma/Applet -u plasmoid/` and
restart plasmashell (`systemctl --user restart plasma-plasmashell`). Check a QML change before the restart with
`plasmawindowed org.amarbaro.gpuwaitingroom`. Colours and radii live in `plasmoid/contents/ui/tokens.js` (amarbaroHQ tokens).

The systemd unit is at `systemd/gpu-waitd.service`; it runs
`~/.local/bin/gpu-waitd` under the user's default target. The plasmoid polls
`$XDG_RUNTIME_DIR/gpu-waiting-room/state.json`, written by the daemon every
~2 s.

## CLI

```sh
gpu-wait submit --priority 10 --vram 8 -- python train.py       # queue a job, print its id
gpu-wait run -- rocm-smi --showmeminfo vram                     # submit + stream logs + exit with the job's code
gpu-wait status <id>                                            # state, priority, last events
gpu-wait list [--all]                                           # queue table (default: waiting/running/reclaiming)
gpu-wait logs <id> [-f]                                         # tail or follow stdout/stderr
gpu-wait cancel <id>                                             # cancel waiting or kill running
gpu-wait set <id> [--shared|--no-shared] [--preemptible|--no-preemptible] [--priority N] [--vram GB]   # edit a waiting job (running: shared/preemptible only)
gpu-wait wait <id>                                               # block until terminal, print result
gpu-wait gpu                                                     # telemetry snapshot
gpu-wait stats [--days 7] [--limit 20]                          # who used the GPU: per-command runs, wall, VRAM, queue wait
gpu-wait submit --dry-run --priority 90 -- python train.py       # predicted queue position/start/VRAM, submits nothing
gpu-wait progress 3/10 [--note TEXT]                              # inside a job: report how far along it is
gpu-wait defer JOB / gpu-wait resume JOB                          # hold a waiting job back / let it compete again
gpu-wait hold [--room gpu|cpu|all] REASON                         # refuse new submissions until released
gpu-wait release [--room gpu|cpu|all]                             # clear an active hold
gpu-wait cpu                                                      # CPU room snapshot
gpu-wait version                                                  # client + daemon version
```

Every subcommand takes `--json` for machine-readable output. `gpu-wait run`
is the agent-facing wrapper: if `GPU_WAITING_ROOM_JOB` is already set (i.e.
the process is itself running inside the waiting room) it executes the
command directly instead of re-queueing.

### Submit flags

`--priority N` `--vram GB` `--timeout S` `--cwd DIR` `--env K=V` (repeatable)
`--preemptible` (the daemon stops it after a waiter waited 10 min and requeues it: make it resumable)
`--exclusive` (timed stint, never preempted, downgraded or joined; not with `--shared`/`--preemptible`)
`--deadline TS` `--after ID` `--after-success` `--cois-task ID`
`--dry-run` (submit only), plus `-- <cmd> ...`.

## Daemon flags (`gpu-waitd`)

`--db PATH` `--socket PATH` `--runs DIR` `--tick S` `--strict-reclaim`
`--reclaim-timeout S` `--thermal-max-c C` `--on-idle CMD` `--state-json PATH` `--preempt-wait S` `--preempt-min-run S` `--low-use-s S`.

## Env overrides

| var | overrides |
|---|---|
| `GPUWR_SOCKET` | `$XDG_RUNTIME_DIR/gpu-waiting-room.sock` |
| `GPUWR_DB` | `~/.local/state/gpuwaitingroom/jobs.db` |
| `GPUWR_RUNS` | `~/.local/state/gpuwaitingroom/runs/` |
| `GPUWR_CLIENT` | the `client` tag CLI submissions report as |

Every job also gets `GPU_WAITING_ROOM_JOB=<job_id>`,
`HSA_OVERRIDE_GFX_VERSION=11.0.0`, `HIP_VISIBLE_DEVICES=0`,
`ROCR_VISIBLE_DEVICES=0` injected (job `env` wins).

## Tests

```sh
uv run pytest -q
```

## Agent skill

Agents that drive GPU jobs should read `skills/gpuwaitingroom/SKILL.md` (copy or symlink it into your skills directory): when to queue, install from a clone, the flags that matter, and queue semantics in one page.

## License

Apache-2.0. See `LICENSE` and `NOTICE`.

## Shared jobs: residents, leases, concurrency

One rule covers all three. A job submitted with `--shared` may run alongside other
shared jobs when the declared VRAM of everything running plus its own fits under
`vram_total - baseline - 512 MiB`. Declared VRAM comes from `--vram`, else from
fingerprint history, else 8 GB. A job without `--shared` may still join running shared jobs (residents), but nothing joins it while it runs.

- **Resident service** (always on): `gpu-wait run --shared --vram 2 -- llama-server ...`
- **Lease** (warm ComfyUI): the process lifetime is the lease.
  `gpu-wait run --shared --vram 4 -- python main.py` keeps ComfyUI resident;
  `gpu-wait run --shared --vram 12 -- tools/comfy-submit.sh workflow.json` holds
  VRAM for one workflow and frees weights on exit.
- **Concurrency** needs nothing else: two shared jobs that fit run together.

`gpu-wait gpu` reports `budget_bytes` and `declared_bytes`.
