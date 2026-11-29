from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest


def _database(path: Path) -> None:
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE feedback (id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, category TEXT NOT NULL, message TEXT NOT NULL, created_at TEXT NOT NULL)"
        )
        db.executemany(
            "INSERT INTO feedback VALUES (?, ?, ?, ?, ?)",
            [
                ("older", "alice", "idea", "An earlier item", "2026-11-27T10:00:00+00:00"),
                ("newer", "alice", "bug", "A newer item", "2026-11-28T10:00:00+00:00"),
                ("bob", "bob", "other", "Another user's item", "2026-11-28T11:00:00+00:00"),
                ("terminal", "alice", "bug", "Ignore \x1b[31mthis\x1b[0m\u202e", "2026-11-28T12:00:00+00:00"),
            ],
        )


def _run_cli(database: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    script = Path(__file__).resolve().parents[1] / "scripts" / "list_feedback.py"
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run(
        [sys.executable, str(script), "--database", str(database), *arguments],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )


def test_feedback_cli_filters_and_limits_without_mutating_data(tmp_path):
    path = tmp_path / "feedback.sqlite"
    _database(path)
    result = _run_cli(path, "--owner", "alice", "--limit", "1")
    assert result.returncode == 0, result.stderr
    items = json.loads(result.stdout)
    assert [item["id"] for item in items] == ["terminal"]
    assert all(item["owner_id"] == "alice" for item in items)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM feedback").fetchone()[0] == 4


def test_feedback_cli_escapes_terminal_control_and_bidi_characters(tmp_path):
    path = tmp_path / "feedback.sqlite"
    _database(path)
    result = _run_cli(path, "--owner", "alice", "--limit", "10")
    assert result.returncode == 0, result.stderr
    assert "\\u001b" in result.stdout
    assert "\\u202e" in result.stdout
    items = json.loads(result.stdout)
    terminal_message = next(item["message"] for item in items if item["id"] == "terminal")
    assert terminal_message == "Ignore \x1b[31mthis\x1b[0m\u202e"


@pytest.mark.parametrize("limit", ["0", "501", "nope"])
def test_feedback_cli_rejects_invalid_limits(tmp_path, limit):
    path = tmp_path / "feedback.sqlite"
    _database(path)
    result = _run_cli(path, "--limit", limit)
    assert result.returncode != 0
    assert "limit" in result.stderr.lower()
