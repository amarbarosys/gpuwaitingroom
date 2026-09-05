#!/usr/bin/env bash
# Run one ComfyUI workflow (API-format JSON) and free weights on exit.
# Usage: gpu-wait run --shared --vram 12 -- tools/comfy-submit.sh workflow.json [http://127.0.0.1:8188]
set -euo pipefail
wf=${1:?workflow.json}; host=${2:-http://127.0.0.1:8188}
trap 'curl -fsS -X POST "$host/free" -H "Content-Type: application/json" \
      -d "{\"unload_models\":true,\"free_memory\":true}" >/dev/null 2>&1 || true' EXIT
id=$(python3 -c 'import json,sys;print(json.dumps({"prompt":json.load(open(sys.argv[1]))}))' "$wf" \
     | curl -fsS -X POST "$host/prompt" -H "Content-Type: application/json" -d @- \
     | python3 -c 'import json,sys;print(json.load(sys.stdin)["prompt_id"])')
echo "prompt_id $id" >&2
while :; do
  hist=$(curl -fsS "$host/history/$id")
  if [ "$hist" != "{}" ]; then
    python3 - "$id" <<'PY' <<<"$hist" || exit 1
import json,sys
h=json.load(sys.stdin)[sys.argv[1]]
if h.get("status",{}).get("status_str")=="error": sys.exit(1)
for node in h.get("outputs",{}).values():
    for img in node.get("images",[]): print(img["filename"])
PY
    exit 0
  fi
  sleep 2
done
