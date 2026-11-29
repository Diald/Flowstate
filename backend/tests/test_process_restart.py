from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest


@pytest.mark.skipif(os.name != "posix", reason="SIGKILL process recovery is exercised on POSIX workers")
def test_os_process_crash_during_external_call_is_interrupted_without_replay(tmp_path):
    backend = Path(__file__).resolve().parents[1]
    helper = Path(__file__).with_name("recovery_process_worker.py")
    database = tmp_path / "process-restart.sqlite"
    marker = tmp_path / "provider-calls.txt"
    run_id_file = tmp_path / "run-id.txt"
    result_file = tmp_path / "recovered-run.json"
    log_path = tmp_path / "worker.log"
    env = os.environ.copy()
    env.update({
        "WORKFLOW_DB": str(database),
        "WORKFLOW_HOST": "127.0.0.1",
        "PYTHONDONTWRITEBYTECODE": "1",
    })
    env.pop("WORKFLOW_INVITE_TOKENS", None)
    env.pop("GEMINI_API_KEY", None)
    env.pop("GOOGLE_API_KEY", None)

    with log_path.open("w", encoding="utf-8") as log:
        original = subprocess.Popen(
            [sys.executable, str(helper), "original", str(marker), str(run_id_file)],
            cwd=backend, env=env, stdout=log, stderr=subprocess.STDOUT,
        )
        try:
            deadline = time.monotonic() + 12
            while time.monotonic() < deadline:
                if marker.exists() and run_id_file.exists():
                    break
                if original.poll() is not None:
                    break
                time.sleep(0.025)
            assert marker.exists() and run_id_file.exists(), log_path.read_text(encoding="utf-8")
            run_id = run_id_file.read_text(encoding="utf-8")
            with sqlite3.connect(database) as db:
                state = db.execute(
                    "SELECT runs.status, node_executions.status FROM runs "
                    "JOIN node_executions ON node_executions.run_id=runs.id "
                    "WHERE runs.id=? AND node_executions.node_id='llm'",
                    (run_id,),
                ).fetchone()
            assert state == ("running", "running")
            assert marker.read_text(encoding="utf-8").splitlines() == ["original"]

            # SIGKILL bypasses FastAPI lifespan shutdown, matching an abrupt process loss.
            original.kill()
            original.wait(timeout=5)
            assert original.returncode == -9
        finally:
            if original.poll() is None:
                original.kill()
                original.wait(timeout=5)

    with sqlite3.connect(database) as db:
        db.execute(
            "UPDATE run_worker_leases SET lease_until='2000-01-01T00:00:00+00:00' WHERE run_id=?",
            (run_id,),
        )

    recovered = subprocess.run(
        [sys.executable, str(helper), "recovery", str(marker), run_id, str(result_file)],
        cwd=backend, env=env, capture_output=True, text=True, timeout=12,
    )
    assert recovered.returncode == 0, recovered.stdout + recovered.stderr
    run = json.loads(result_file.read_text(encoding="utf-8"))
    assert run["status"] == "interrupted"
    assert run["nodes"][0]["status"] == "succeeded"
    assert run["nodes"][0]["outputs"] == {"value": {"text": "once"}}
    assert run["nodes"][1]["status"] == "interrupted"
    assert "side effects are uncertain" in run["error"]["message"]
    assert marker.read_text(encoding="utf-8").splitlines() == ["original"]
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT COUNT(*) FROM run_jobs WHERE run_id=?", (run_id,)).fetchone()[0] == 1
