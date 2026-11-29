"""Exercise health, workflow validation, and a complete mock run on a temp DB."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient

from app.main import app


def main() -> None:
    repository_root = Path(__file__).resolve().parents[2]
    sample_path = repository_root / "examples" / "sample-workflow.json"
    definition = json.loads(sample_path.read_text(encoding="utf-8"))
    smoke_token = "smoke-only-token-not-used-outside-this-process-000000"
    previous_invites = os.environ.get("WORKFLOW_INVITE_TOKENS")
    os.environ["WORKFLOW_INVITE_TOKENS"] = json.dumps({"smoke": smoke_token})

    try:
        with tempfile.TemporaryDirectory(prefix="flowstate-smoke-") as temp_dir:
            from app import main as api

            api.DB_PATH = Path(temp_dir) / "smoke.sqlite"
            headers = {"Authorization": f"Bearer {smoke_token}"}
            with TestClient(app) as client:
                health = client.get("/api/health")
                assert health.status_code == 200 and health.json() == {"status": "ok"}, health.text
                created = client.post("/api/workflows", headers=headers, json={
                    "name": "Setup smoke workflow", "description": "Temporary local setup check", "definition": definition,
                })
                assert created.status_code == 200, created.text
                workflow_id = created.json()["id"]
                validation = client.post(f"/api/workflows/{workflow_id}/validate", headers=headers)
                assert validation.status_code == 200 and validation.json()["valid"], validation.text
                started = client.post(f"/api/workflows/{workflow_id}/runs", headers=headers, json={"input": {"text": "setup verification"}})
                assert started.status_code == 202, started.text
                run_id = started.json()["id"]
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    run = client.get(f"/api/runs/{run_id}", headers=headers).json()
                    if run["status"] in {"succeeded", "failed", "cancelled", "interrupted"}:
                        break
                    time.sleep(0.025)
                assert run["status"] == "succeeded", run
                assert run["output"]["value"] == "Mock response: Summarize this: setup verification", run["output"]
                assert [node["status"] for node in run["nodes"]] == ["succeeded", "succeeded", "succeeded"]
                assert client.get("/api/usage", headers=headers).json()["user_attempts"] == 0
            print("Setup smoke passed: SQLite health, sample validation, mock run, and node inspection. No provider call was made.")
    finally:
        if previous_invites is None:
            os.environ.pop("WORKFLOW_INVITE_TOKENS", None)
        else:
            os.environ["WORKFLOW_INVITE_TOKENS"] = previous_invites


if __name__ == "__main__":
    main()
