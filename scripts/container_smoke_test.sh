#!/usr/bin/env bash
set -euo pipefail

project_name="visual-workflow-smoke-$$"
if [ "$(uname -s)" = "Darwin" ]; then
  tmp_root=/private/tmp
else
  tmp_root="${TMPDIR:-/tmp}"
fi
backup_dir="$(mktemp -d "$tmp_root/visual-workflow-backups.XXXXXX")"
chmod 700 "$backup_dir"

# The API runs as uid/gid 10001. Linux bind mounts retain host ownership, so
# make this disposable test directory writable only by that service identity.
if [ "$(uname -s)" = "Linux" ]; then
  if [ "$(id -u)" -eq 0 ]; then
    chown 10001:10001 "$backup_dir"
  else
    sudo chown 10001:10001 "$backup_dir"
  fi
fi

export WORKFLOW_INVITE_TOKENS='{"ci-smoke":"ci-only-placeholder-token-0123456789abcdef"}'
export WORKFLOW_BACKUP_DIR="$backup_dir"

cleanup() {
  docker compose -p "$project_name" down -v --remove-orphans >/dev/null 2>&1 || true
  if [ "$(uname -s)" = "Linux" ]; then
    if [ "$(id -u)" -eq 0 ]; then
      chown "$(id -u):$(id -g)" "$backup_dir"
    else
      sudo chown "$(id -u):$(id -g)" "$backup_dir"
    fi
  fi
  rm -rf "$backup_dir"
}
trap cleanup EXIT

docker compose -p "$project_name" config --quiet
docker compose -p "$project_name" up --build -d --wait

page="$(docker compose -p "$project_name" exec -T frontend wget -qO- http://127.0.0.1:8080/)"
printf '%s' "$page" | grep -q '<title>Flowstate'
health="$(docker compose -p "$project_name" exec -T frontend wget -qO- http://127.0.0.1:8080/api/health)"
test "$health" = '{"status":"ok"}'

ids="$(docker compose -p "$project_name" exec -T api python - <<'PY'
import json
import time
import urllib.request

base = "http://127.0.0.1:8000/api"
token = "ci-only-placeholder-token-0123456789abcdef"

def call(path, method="GET", body=None):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        base + path,
        data=data,
        method=method,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.load(response)

graph = {
    "schema_version": "1.0",
    "nodes": [
        {"id": "input", "type": "input", "position": {"x": 0, "y": 0}, "data": {"label": "Input", "kind": "input", "config": {}}},
        {"id": "llm", "type": "mock_llm", "position": {"x": 200, "y": 0}, "data": {"label": "Mock", "kind": "mock_llm", "config": {"prompt": "Hello {{nodes.input.value.name}}"}}},
        {"id": "output", "type": "output", "position": {"x": 400, "y": 0}, "data": {"label": "Output", "kind": "output", "config": {"value": "{{nodes.llm.text}}"}}},
    ],
    "edges": [{"id": "a", "source": "input", "target": "llm"}, {"id": "b", "source": "llm", "target": "output"}],
}
workflow = call("/workflows", "POST", {"name": "Container smoke", "description": "", "definition": graph})
run = call(f"/workflows/{workflow['id']}/runs", "POST", {"input": {"name": "Ada"}})
call("/feedback", "POST", {"category": "bug", "message": "Container smoke feedback."})
for _ in range(100):
    run = call(f"/runs/{run['id']}")
    if run["status"] in {"succeeded", "failed", "cancelled", "interrupted"}:
        break
    time.sleep(0.1)
assert run["status"] == "succeeded", run
assert run["output"]["value"] == "Mock response: Hello Ada", run
event_request = urllib.request.Request(
    base + f"/runs/{run['id']}/events",
    headers={"Authorization": f"Bearer {token}"},
)
with urllib.request.urlopen(event_request, timeout=10) as response:
    events = response.read().decode()
assert '"status":"succeeded"' in events, events
print(f"{workflow['id']} {run['id']}")
PY
)"
read -r workflow_id run_id <<< "$ids"

docker compose -p "$project_name" exec -T api \
  python /app/scripts/db_backup.py rotate --directory /backups --keep-last 2
docker compose -p "$project_name" exec -T api \
  python /app/scripts/db_backup.py rotate --directory /backups --keep-last 1
backup_count="$(find "$backup_dir" -maxdepth 1 -type f -name 'visual-workflow-*.sqlite' | wc -l | tr -d ' ')"
test "$backup_count" = 1
backup_name="$(basename "$(find "$backup_dir" -maxdepth 1 -type f -name 'visual-workflow-*.sqlite' -print -quit)")"
docker compose -p "$project_name" exec -T api python -c \
  "import os,stat; assert stat.S_IMODE(os.stat('/backups/$backup_name').st_mode) == 0o600"

docker compose -p "$project_name" stop api
docker compose -p "$project_name" run --rm --no-deps api \
  python /app/scripts/db_backup.py restore "/backups/$backup_name" --database /data/workflow.db
docker compose -p "$project_name" up -d --wait api

docker compose -p "$project_name" exec -T api python - "$workflow_id" "$run_id" <<'PY'
import json
import os
import sys
import urllib.request

base = "http://127.0.0.1:8000/api"
token = "ci-only-placeholder-token-0123456789abcdef"

def get(path):
    request = urllib.request.Request(base + path, headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.load(response)

workflow = get(f"/workflows/{sys.argv[1]}")
run = get(f"/runs/{sys.argv[2]}")
assert workflow["name"] == "Container smoke", workflow
assert run["status"] == "succeeded" and run["output"]["value"] == "Mock response: Hello Ada", run
assert any(".pre-restore-" in name for name in os.listdir("/data"))
PY
feedback_json="$(docker compose -p "$project_name" exec -T api \
  python /app/scripts/list_feedback.py --database /data/workflow.db --owner ci-smoke --limit 10)"
FEEDBACK_JSON="$feedback_json" python3 -c \
  'import json,os; rows=json.loads(os.environ["FEEDBACK_JSON"]); assert any(row["message"] == "Container smoke feedback." for row in rows)'
echo "Container smoke passed: UI/API health, authenticated mock run, SSE, operator feedback review, backup rotation, restore, and restart persistence."
