# gpu-waiting-room

Local GPU resource manager for the AMD Radeon RX 7900 XTX (RDNA3 / `gfx1100`,
24 GB). One admission queue instead of every AI agent, ComfyUI run, or batch
job racing for VRAM directly. See `Plan.md` for the design and
`docs/architecture.md` / `docs/protocol.md` for current truth.

Python stdlib only at runtime; `pytest` is the only dev dependency.

## Install

```sh
uv tool install .                                  # gpu-wait, gpu-waitd -> ~/.local/bin
systemctl --user enable --now gpu-waitd            # user unit, autostarts the daemon
kpackagetool6 -t Plasma/Applet -i plasmoid/         # org.amarbaro.gpuwaitingroom panel widget
```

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
gpu-wait wait <id>                                               # block until terminal, print result
gpu-wait gpu                                                     # telemetry snapshot
gpu-wait submit --dry-run --priority 90 -- python train.py       # predicted queue position/start/VRAM, submits nothing
```

Every subcommand takes `--json` for machine-readable output. `gpu-wait run`
is the agent-facing wrapper: if `GPU_WAITING_ROOM_JOB` is already set (i.e.
the process is itself running inside the waiting room) it executes the
command directly instead of re-queueing.

### Submit flags

`--priority N` `--vram GB` `--timeout S` `--cwd DIR` `--env K=V` (repeatable)
`--preemptible` `--deadline TS` `--after ID` `--after-success` `--cois-task ID`
`--dry-run` (submit only), plus `-- <cmd> ...`.

## Daemon flags (`gpu-waitd`)

`--db PATH` `--socket PATH` `--runs DIR` `--tick S` `--strict-reclaim`
`--reclaim-timeout S` `--thermal-max-c C` `--on-idle CMD` `--state-json PATH`.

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
