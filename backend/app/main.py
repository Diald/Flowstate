from __future__ import annotations

import json
import ipaddress
import logging
import os
import sqlite3
import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, AsyncIterator, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from starlette.background import BackgroundTask
from pydantic import BaseModel, Field, field_validator
from .auth import authenticate as authenticate_user, load_invite_tokens
from .providers.registry import providers
from .workflow.compiler import WorkflowCompiler
from .workflow.constants import MAX_ACTIVE_RUNS_PER_USER, MAX_API_REQUESTS_PER_MINUTE, MAX_GEMINI_CALLS_PER_UTC_DAY, MAX_GEMINI_CALLS_PER_USER_PER_UTC_DAY, MAX_OUTPUT_BYTES, MAX_REQUEST_BODY_BYTES, MAX_RUN_SECONDS, MAX_RUNS_PER_USER_PER_UTC_DAY, UNAVAILABLE
from .workflow.executor import WorkflowExecutor
from .workflow.graph import normalize_graph
from .workflow.registry import default_node_registry
from .workflow.validator import validate_graph, workflow_validator

workflow_executor = WorkflowExecutor(compiler=WorkflowCompiler(), registry=default_node_registry())
logger = logging.getLogger("flowstate.workflow")

DB_PATH = Path(os.getenv("WORKFLOW_DB", str(Path(__file__).resolve().parents[1] / "workflow.db")))
RUN_TASKS: dict[str, asyncio.Task[Any]] = {}
WORKER_ID = str(uuid.uuid4())
WORKER_LEASE_SECONDS = 30
WORKER_HEARTBEAT_SECONDS = 5
WORKER_SCAN_SECONDS = 2
WORKER_SHUTDOWN_GRACE_SECONDS = float(os.getenv("WORKFLOW_SHUTDOWN_GRACE_SECONDS", str(MAX_RUN_SECONDS + 2)))
MAX_FEEDBACK_PER_USER_PER_UTC_DAY = 20
MAX_RUN_EVENT_STREAMS = 100
MAX_RUN_EVENT_STREAMS_PER_USER = 5
ACTIVE_RUN_EVENT_STREAMS: dict[str, int] = {}
SHUTTING_DOWN = False
DISPATCH_TASK: asyncio.Task[Any] | None = None
LEASE_LOST_RUNS: set[str] = set()


def connect() -> sqlite3.Connection:
    db = sqlite3.connect(DB_PATH)
    db.row_factory = sqlite3.Row
    # Overwrite deleted cells in the active database instead of leaving their
    # prior contents in SQLite free pages. Backups and filesystem snapshots
    # remain subject to their own retention policy.
    db.execute("PRAGMA secure_delete=ON")
    return db


def _reserve_run_event_stream(user_id: str) -> None:
    active_total = sum(ACTIVE_RUN_EVENT_STREAMS.values())
    active_for_user = ACTIVE_RUN_EVENT_STREAMS.get(user_id, 0)
    if active_total >= MAX_RUN_EVENT_STREAMS or active_for_user >= MAX_RUN_EVENT_STREAMS_PER_USER:
        raise HTTPException(429, "Too many live run update streams. Close an existing stream and try again.")
    ACTIVE_RUN_EVENT_STREAMS[user_id] = active_for_user + 1


def _release_run_event_stream(user_id: str) -> None:
    active_for_user = ACTIVE_RUN_EVENT_STREAMS.get(user_id, 0)
    if active_for_user <= 1:
        ACTIVE_RUN_EVENT_STREAMS.pop(user_id, None)
    else:
        ACTIVE_RUN_EVENT_STREAMS[user_id] = active_for_user - 1


def _create_workflow_version(
    db: sqlite3.Connection, workflow_id: str, definition: dict[str, Any], owner_id: str, stamp: str,
) -> tuple[str, int]:
    version_number = db.execute(
        "SELECT COALESCE(MAX(version_number), 0) + 1 FROM workflow_versions WHERE workflow_id=?",
        (workflow_id,),
    ).fetchone()[0]
    version_id = str(uuid.uuid4())
    db.execute(
        "INSERT INTO workflow_versions (id, workflow_id, version_number, schema_version, definition_json, created_at, created_by) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (version_id, workflow_id, version_number, str(definition.get("schema_version", "1.0")), json.dumps(definition), stamp, owner_id),
    )
    return version_id, version_number


def _find_workflow_version(db: sqlite3.Connection, workflow_id: str, definition: dict[str, Any]) -> sqlite3.Row | None:
    for version in db.execute(
        "SELECT id, version_number, definition_json FROM workflow_versions WHERE workflow_id=? ORDER BY version_number DESC",
        (workflow_id,),
    ).fetchall():
        if json.loads(version["definition_json"]) == definition:
            return version
    return None


def _interrupt_unfinished_node_records(db: sqlite3.Connection, run_id: str, message: str) -> None:
    rows = db.execute(
        "SELECT id, logs FROM node_executions WHERE run_id=? AND status IN ('running', 'cancelled')",
        (run_id,),
    ).fetchall()
    for row in rows:
        logs = json.loads(row["logs"])
        note = "Interrupted during recovery; this node was not retried."
        if note not in logs:
            logs.append(note)
        db.execute(
            "UPDATE node_executions SET status='interrupted', error_json=?, logs=? WHERE id=?",
            (json.dumps({"message": message}), json.dumps(logs), row["id"]),
        )


def init_db() -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    # SQLite otherwise follows the process umask, which can leave workflow
    # inputs, prompts, and outputs readable by other local accounts.
    descriptor = os.open(DB_PATH, os.O_CREAT | os.O_RDWR, 0o600)
    os.close(descriptor)
    os.chmod(DB_PATH, 0o600)
    with connect() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS workflows (
          id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
          definition TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
          owner_id TEXT NOT NULL DEFAULT 'local'
        );
        CREATE TABLE IF NOT EXISTS runs (
          id TEXT PRIMARY KEY, workflow_id TEXT NOT NULL, status TEXT NOT NULL,
          input_json TEXT NOT NULL, output_json TEXT, error_json TEXT,
          started_at TEXT NOT NULL, completed_at TEXT
        );
        CREATE TABLE IF NOT EXISTS workflow_versions (
          id TEXT PRIMARY KEY, workflow_id TEXT NOT NULL, version_number INTEGER NOT NULL,
          schema_version TEXT NOT NULL, definition_json TEXT NOT NULL, created_at TEXT NOT NULL,
          created_by TEXT NOT NULL, UNIQUE(workflow_id, version_number)
        );
        CREATE TABLE IF NOT EXISTS run_versions (
          run_id TEXT PRIMARY KEY, workflow_version_id TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS api_rate_limits (
          owner_id TEXT NOT NULL, window_start INTEGER NOT NULL, request_count INTEGER NOT NULL,
          PRIMARY KEY(owner_id, window_start)
        );
        CREATE TABLE IF NOT EXISTS run_jobs (
          run_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, graph_json TEXT NOT NULL,
          created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS run_worker_leases (
          run_id TEXT PRIMARY KEY, worker_id TEXT NOT NULL, heartbeat_at TEXT NOT NULL,
          lease_until TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS llm_call_usage (
          id TEXT PRIMARY KEY, run_id TEXT NOT NULL, provider TEXT NOT NULL,
          model TEXT NOT NULL, requested_at TEXT NOT NULL,
          owner_id TEXT NOT NULL DEFAULT 'local', input_tokens INTEGER,
          output_tokens INTEGER, usage_reported INTEGER NOT NULL DEFAULT 0,
          reserved_cost_usd REAL NOT NULL DEFAULT 0, cost_usd REAL
        );
        CREATE TABLE IF NOT EXISTS feedback (
          id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, category TEXT NOT NULL,
          message TEXT NOT NULL, created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS node_executions (
          id TEXT PRIMARY KEY, run_id TEXT NOT NULL, node_id TEXT NOT NULL,
          node_name TEXT NOT NULL, status TEXT NOT NULL, input_json TEXT NOT NULL,
          output_json TEXT, error_json TEXT, logs TEXT NOT NULL, duration_ms INTEGER NOT NULL,
          provider_metadata_json TEXT
        );
        """)
        workflow_columns = {row["name"] for row in db.execute("PRAGMA table_info(workflows)").fetchall()}
        if "owner_id" not in workflow_columns:
            db.execute("ALTER TABLE workflows ADD COLUMN owner_id TEXT NOT NULL DEFAULT 'local'")
        for workflow in db.execute("SELECT id, definition, created_at, owner_id FROM workflows").fetchall():
            if db.execute("SELECT 1 FROM workflow_versions WHERE workflow_id=? LIMIT 1", (workflow["id"],)).fetchone():
                continue
            definition = json.loads(workflow["definition"])
            _create_workflow_version(db, workflow["id"], definition, workflow["owner_id"], workflow["created_at"])
        for run in db.execute(
            "SELECT r.id, r.workflow_id, r.started_at, w.owner_id, j.graph_json "
            "FROM runs r JOIN workflows w ON w.id=r.workflow_id "
            "LEFT JOIN run_jobs j ON j.run_id=r.id "
            "WHERE r.id NOT IN (SELECT run_id FROM run_versions)"
        ).fetchall():
            definition_json = run["graph_json"] or db.execute(
                "SELECT definition_json FROM workflow_versions WHERE workflow_id=? ORDER BY version_number DESC LIMIT 1",
                (run["workflow_id"],),
            ).fetchone()["definition_json"]
            definition = json.loads(definition_json)
            version = None
            for candidate in db.execute(
                "SELECT id, version_number, definition_json FROM workflow_versions WHERE workflow_id=? ORDER BY version_number DESC",
                (run["workflow_id"],),
            ).fetchall():
                if json.loads(candidate["definition_json"]) == definition:
                    version = candidate
                    break
            if version is None:
                version_id, _ = _create_workflow_version(db, run["workflow_id"], definition, run["owner_id"], run["started_at"])
            else:
                version_id = version["id"]
            db.execute("INSERT OR IGNORE INTO run_versions (run_id, workflow_version_id) VALUES (?, ?)", (run["id"], version_id))
        columns = {row["name"] for row in db.execute("PRAGMA table_info(node_executions)").fetchall()}
        if "provider_metadata_json" not in columns:
            db.execute("ALTER TABLE node_executions ADD COLUMN provider_metadata_json TEXT")
        usage_columns = {row["name"] for row in db.execute("PRAGMA table_info(llm_call_usage)").fetchall()}
        for name, declaration in (
            ("owner_id", "TEXT NOT NULL DEFAULT 'local'"),
            ("input_tokens", "INTEGER"),
            ("output_tokens", "INTEGER"),
            ("usage_reported", "INTEGER NOT NULL DEFAULT 0"),
            ("reserved_cost_usd", "REAL NOT NULL DEFAULT 0"),
            ("cost_usd", "REAL"),
        ):
            if name not in usage_columns:
                db.execute(f"ALTER TABLE llm_call_usage ADD COLUMN {name} {declaration}")
        db.execute(
            "UPDATE llm_call_usage SET owner_id=COALESCE((SELECT workflows.owner_id FROM runs JOIN workflows ON workflows.id=runs.workflow_id WHERE runs.id=llm_call_usage.run_id), owner_id)"
        )
        db.execute(
            "UPDATE runs SET status='interrupted', error_json=CASE WHEN EXISTS (SELECT 1 FROM node_executions WHERE node_executions.run_id=runs.id AND status IN ('running', 'cancelled')) "
            "THEN ? ELSE ? END, completed_at=? WHERE status IN ('running', 'waiting', 'cancelling') "
            "AND id NOT IN (SELECT run_id FROM run_jobs) AND id NOT IN (SELECT run_id FROM run_worker_leases WHERE lease_until>?)",
            (json.dumps({"message": "A node was in progress without a recoverable job snapshot; its side effects are uncertain and require manual review."}),
             json.dumps({"message": "Run has no recoverable job snapshot and requires manual intervention."}), now(), now()),
        )
        db.execute(
            "UPDATE runs SET status=CASE WHEN EXISTS (SELECT 1 FROM node_executions WHERE node_executions.run_id=runs.id AND status IN ('running', 'cancelled')) THEN 'interrupted' ELSE 'failed' END, "
            "error_json=CASE WHEN EXISTS (SELECT 1 FROM node_executions WHERE node_executions.run_id=runs.id AND status IN ('running', 'cancelled')) "
            "THEN ? ELSE ? END, completed_at=? WHERE status='queued' "
            "AND id NOT IN (SELECT run_id FROM run_jobs) AND id NOT IN (SELECT run_id FROM run_worker_leases WHERE lease_until>?)",
            (json.dumps({"message": "A node was in progress without a recoverable job snapshot; its side effects are uncertain and require manual review."}),
             json.dumps({"message": "Queued run has no safe recoverable job snapshot."}), now(), now()),
        )
        for row in db.execute(
            "SELECT id FROM runs WHERE status='interrupted' AND id NOT IN (SELECT run_id FROM run_jobs) "
            "AND id NOT IN (SELECT run_id FROM run_worker_leases WHERE lease_until>?)",
            (now(),),
        ).fetchall():
            _interrupt_unfinished_node_records(
                db, row["id"], "Execution was abandoned without a recoverable job snapshot; inspect possible side effects manually.",
            )


def _is_loopback_host(host: str) -> bool:
    normalized_host = host.strip().strip("[]").rstrip(".").lower()
    try:
        return ipaddress.ip_address(normalized_host).is_loopback
    except ValueError:
        return normalized_host == "localhost"


def validate_bind_security(host: str | None = None, invite_tokens: dict[str, str] | None = None) -> None:
    configured_host = os.getenv("WORKFLOW_HOST", "127.0.0.1") if host is None else host
    configured_invites = load_invite_tokens() if invite_tokens is None else invite_tokens
    if not _is_loopback_host(configured_host) and not configured_invites:
        raise RuntimeError(
            "WORKFLOW_HOST is non-loopback; configure WORKFLOW_INVITE_TOKENS before starting the API."
        )


def validate_remote_gemini_budget(
    host: str,
    *,
    api_key_configured: bool,
    cost_settings: tuple[Decimal | None, Decimal | None, Decimal | None],
) -> None:
    """Require a meaningful estimated-spend ceiling before exposing live Gemini calls remotely."""
    if _is_loopback_host(host) or not api_key_configured:
        return
    input_rate, output_rate, daily_budget = cost_settings
    if any(value is None or value <= 0 for value in (input_rate, output_rate, daily_budget)):
        raise RuntimeError(
            "Non-loopback Gemini access requires positive input/output token rates and "
            "GEMINI_DAILY_BUDGET_USD; configure current provider pricing and a daily spend limit."
        )


def validate_remote_http_secret_policy(
    host: str,
    *,
    secrets_configured: bool,
    allowed_hosts_configured: bool,
) -> None:
    """Keep remote per-user HTTP credentials bound to an operator allowlist."""
    if not _is_loopback_host(host) and secrets_configured and not allowed_hosts_configured:
        raise RuntimeError(
            "Non-loopback HTTP_SECRET_VALUES requires HTTP_ALLOWED_HOSTS with exact destination hosts."
        )


def allowed_origins(value: str | None = None) -> list[str]:
    configured = os.getenv("WORKFLOW_ALLOWED_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173") if value is None else value
    return list(dict.fromkeys(origin.strip().rstrip("/") for origin in configured.split(",") if origin.strip()))


@asynccontextmanager
async def app_lifespan(_app: FastAPI) -> AsyncIterator[None]:
    startup()
    try:
        yield
    finally:
        await shutdown()


class _RequestBodyTooLarge(Exception):
    pass


class RequestBodyLimitMiddleware:
    """Reject oversized API writes before FastAPI buffers/parses their bodies."""

    def __init__(self, app: Any, max_bytes: int = MAX_REQUEST_BODY_BYTES) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http" or scope.get("method") not in {"POST", "PATCH", "PUT"} or not scope.get("path", "").startswith("/api/"):
            await self.app(scope, receive, send)
            return

        content_length = next((value for key, value in scope.get("headers", []) if key.lower() == b"content-length"), None)
        if content_length:
            try:
                if int(content_length) > self.max_bytes:
                    await self._reject(send)
                    return
            except ValueError:
                pass

        received = 0
        response_started = False

        async def limited_receive() -> dict[str, Any]:
            nonlocal received
            message = await receive()
            if message.get("type") == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    raise _RequestBodyTooLarge()
            return message

        async def tracked_send(message: dict[str, Any]) -> None:
            nonlocal response_started
            if message.get("type") == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracked_send)
        except _RequestBodyTooLarge:
            if response_started:
                return
            await self._reject(send)

    async def _reject(self, send: Any) -> None:
        body = json.dumps({"detail": f"Request body exceeds the {self.max_bytes}-byte limit."}).encode()
        await send({"type": "http.response.start", "status": 413, "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})


app = FastAPI(title="Visual Workflow API", version="0.1.0", lifespan=app_lifespan)
app.add_middleware(RequestBodyLimitMiddleware)
app.add_middleware(CORSMiddleware, allow_origins=allowed_origins(), allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"], allow_headers=["Authorization", "Content-Type"])


def startup() -> None:
    global DISPATCH_TASK, SHUTTING_DOWN
    SHUTTING_DOWN = False
    invite_tokens = load_invite_tokens()
    validate_bind_security(invite_tokens=invite_tokens)
    cost_settings = _gemini_cost_settings()
    configured_host = os.getenv("WORKFLOW_HOST", "127.0.0.1")
    validate_remote_gemini_budget(
        configured_host,
        api_key_configured=bool((os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()),
        cost_settings=cost_settings,
    )
    validate_remote_http_secret_policy(
        configured_host,
        secrets_configured=bool(os.getenv("HTTP_SECRET_VALUES", "").strip()),
        allowed_hosts_configured=any(host.strip() for host in os.getenv("HTTP_ALLOWED_HOSTS", "").split(",")),
    )
    init_db()
    _dispatch_available_jobs()
    DISPATCH_TASK = asyncio.create_task(_dispatch_loop())


async def shutdown() -> None:
    global SHUTTING_DOWN, DISPATCH_TASK
    SHUTTING_DOWN = True
    if DISPATCH_TASK:
        DISPATCH_TASK.cancel()
        await asyncio.gather(DISPATCH_TASK, return_exceptions=True)
        DISPATCH_TASK = None
    active = [task for task in RUN_TASKS.values() if not task.done()]
    if not active:
        return
    _, pending = await asyncio.wait(active, timeout=WORKER_SHUTDOWN_GRACE_SECONDS)
    if pending:
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)


def _dispatch_available_jobs() -> None:
    if SHUTTING_DOWN:
        return
    with connect() as db:
        rows = db.execute(
            "SELECT run_id FROM run_jobs JOIN runs ON runs.id=run_jobs.run_id "
            "WHERE runs.status IN ('queued', 'running', 'waiting', 'cancelling') ORDER BY run_jobs.created_at"
        ).fetchall()
    for row in rows:
        run_id = row["run_id"]
        task = RUN_TASKS.get(run_id)
        if task is None or task.done():
            claimed = _claim_run_job(run_id, WORKER_ID)
            if claimed is not None:
                RUN_TASKS[run_id] = asyncio.create_task(execute_run_background(**claimed))


async def _dispatch_loop() -> None:
    while not SHUTTING_DOWN:
        await asyncio.sleep(WORKER_SCAN_SECONDS)
        _dispatch_available_jobs()


def _claim_run_job(run_id: str, worker_id: str) -> dict[str, Any] | None:
    """Atomically claim queued work or resume only at a persisted node boundary."""
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT r.id, r.workflow_id, r.status, r.input_json, j.owner_id, j.graph_json, l.worker_id, l.lease_until "
            "FROM runs r LEFT JOIN run_jobs j ON j.run_id=r.id LEFT JOIN run_worker_leases l ON l.run_id=r.id "
            "WHERE r.id=?",
            (run_id,),
        ).fetchone()
        if not row:
            return None
        if row["status"] not in {"queued", "running", "waiting", "cancelling"}:
            db.execute("DELETE FROM run_worker_leases WHERE run_id=?", (run_id,))
            return None
        current_time = now()
        if row["lease_until"] and row["lease_until"] > current_time:
            return None
        if not row["graph_json"] or not row["owner_id"]:
            unfinished = db.execute(
                "SELECT 1 FROM node_executions WHERE run_id=? AND status IN ('running', 'cancelled') LIMIT 1",
                (run_id,),
            ).fetchone()
            next_status = "interrupted" if unfinished or row["status"] != "queued" else "failed"
            message = (
                "A node was in progress without a recoverable job snapshot; its side effects are uncertain and require manual review."
                if unfinished else "Run has no recoverable job snapshot and requires manual intervention."
            )
            db.execute(
                "UPDATE runs SET status=?, error_json=?, completed_at=? WHERE id=?",
                (next_status, json.dumps({"message": message}), current_time, run_id),
            )
            if unfinished:
                _interrupt_unfinished_node_records(db, run_id, message)
            db.execute("DELETE FROM run_worker_leases WHERE run_id=?", (run_id,))
            return None
        if row["status"] == "waiting":
            db.execute("UPDATE runs SET status='interrupted', error_json=?, completed_at=? WHERE id=?", (json.dumps({"message": "Waiting runs are not supported by this worker and require manual intervention."}), current_time, run_id))
            db.execute("DELETE FROM run_worker_leases WHERE run_id=?", (run_id,))
            return None
        if row["status"] == "cancelling":
            cancelled_nodes = db.execute("SELECT * FROM node_executions WHERE run_id=? AND status IN ('running', 'cancelled')", (run_id,)).fetchall()
            all_node_states = {node["status"] for node in db.execute("SELECT status FROM node_executions WHERE run_id=?", (run_id,)).fetchall()}
            has_unknown = any(state not in {"running", "cancelled", "succeeded", "skipped", "failed"} for state in all_node_states)
            if cancelled_nodes or has_unknown:
                interrupted_message = "Run stopped during cancellation with an uncertain node execution. Its side effects were not retried; manual intervention is required."
                for node in cancelled_nodes:
                    old_logs = json.loads(node["logs"])
                    old_logs.append("Interrupted during cancellation after worker lease expiration; this node was not retried.")
                    db.execute(
                        "UPDATE node_executions SET status='interrupted', error_json=?, logs=? WHERE id=?",
                        (json.dumps({"message": interrupted_message}), json.dumps(old_logs), node["id"]),
                    )
                if has_unknown:
                    db.execute(
                        "UPDATE node_executions SET status='interrupted', error_json=? WHERE run_id=? AND status NOT IN ('running', 'cancelled', 'succeeded', 'skipped', 'failed')",
                        (json.dumps({"message": interrupted_message}), run_id),
                    )
                db.execute("UPDATE runs SET status='interrupted', error_json=?, completed_at=? WHERE id=?", (json.dumps({"message": interrupted_message}), current_time, run_id))
            else:
                failed = db.execute("SELECT error_json FROM node_executions WHERE run_id=? AND status='failed' ORDER BY rowid LIMIT 1", (run_id,)).fetchone()
                if failed:
                    db.execute("UPDATE runs SET status='failed', error_json=?, completed_at=? WHERE id=?", (failed["error_json"] or json.dumps({"message": "A node failed before cancellation completed."}), current_time, run_id))
                else:
                    db.execute("UPDATE runs SET status='cancelled', error_json=?, completed_at=? WHERE id=?", (json.dumps({"message": "Run cancellation was completed after its worker stopped."}), current_time, run_id))
            db.execute("DELETE FROM run_worker_leases WHERE run_id=?", (run_id,))
            final_status = db.execute("SELECT status FROM runs WHERE id=?", (run_id,)).fetchone()["status"]
            if final_status in {"failed", "cancelled"}:
                db.execute("DELETE FROM run_jobs WHERE run_id=?", (run_id,))
            return None
        node_rows = db.execute("SELECT * FROM node_executions WHERE run_id=? ORDER BY rowid", (run_id,)).fetchall()
        node_states = {node["status"] for node in node_rows}
        if "running" in node_states or "cancelled" in node_states:
            interrupted_message = "A node was interrupted while executing. Its side effects are uncertain; this run was not retried and requires manual intervention."
            uncertain_nodes = [node for node in node_rows if node["status"] in {"running", "cancelled"}]
            for node in uncertain_nodes:
                old_logs = json.loads(node["logs"])
                old_logs.append("Interrupted after worker lease expiration; this node was not retried.")
                db.execute(
                    "UPDATE node_executions SET status='interrupted', error_json=?, logs=? WHERE id=?",
                    (json.dumps({"message": interrupted_message}), json.dumps(old_logs), node["id"]),
                )
            db.execute("UPDATE runs SET status='interrupted', error_json=?, completed_at=? WHERE id=?", (json.dumps({"message": interrupted_message}), current_time, run_id))
            db.execute("DELETE FROM run_worker_leases WHERE run_id=?", (run_id,))
            return None
        failed_node = next((node for node in node_rows if node["status"] == "failed"), None)
        if failed_node:
            error = json.loads(failed_node["error_json"]) if failed_node["error_json"] else {"message": "A node failed before the run reached a terminal state."}
            db.execute("UPDATE runs SET status='failed', error_json=?, completed_at=? WHERE id=?", (json.dumps(error), current_time, run_id))
            db.execute("DELETE FROM run_worker_leases WHERE run_id=?", (run_id,))
            db.execute("DELETE FROM run_jobs WHERE run_id=?", (run_id,))
            return None
        if "cancelled" in node_states:
            db.execute("UPDATE runs SET status='cancelled', error_json=?, completed_at=? WHERE id=?", (json.dumps({"message": "Run was cancelled before the process stopped."}), current_time, run_id))
            db.execute("DELETE FROM run_worker_leases WHERE run_id=?", (run_id,))
            db.execute("DELETE FROM run_jobs WHERE run_id=?", (run_id,))
            return None
        if any(state not in {"succeeded", "skipped"} for state in node_states):
            db.execute("UPDATE runs SET status='interrupted', error_json=?, completed_at=? WHERE id=?", (json.dumps({"message": "Run contains an unknown node state and requires manual intervention."}), current_time, run_id))
            return None
        lease_until = (datetime.now(timezone.utc) + timedelta(seconds=WORKER_LEASE_SECONDS)).isoformat()
        db.execute(
            "INSERT INTO run_worker_leases VALUES (?, ?, ?, ?) ON CONFLICT(run_id) DO UPDATE SET worker_id=excluded.worker_id, heartbeat_at=excluded.heartbeat_at, lease_until=excluded.lease_until",
            (run_id, worker_id, current_time, lease_until),
        )
        resume_records = [{
            "node_id": node["node_id"], "node_name": node["node_name"], "status": node["status"],
            "inputs": json.loads(node["input_json"]), "outputs": json.loads(node["output_json"]) if node["output_json"] else {},
            "error": json.loads(node["error_json"]) if node["error_json"] else None,
            "logs": json.loads(node["logs"]), "duration_ms": node["duration_ms"],
            "provider_metadata": json.loads(node["provider_metadata_json"]) if node["provider_metadata_json"] else None,
        } for node in node_rows]
        return {
            "workflow_id": row["workflow_id"], "graph": json.loads(row["graph_json"]),
            "run_input": json.loads(row["input_json"]), "run_id": run_id,
            "user_id": row["owner_id"], "resume_records": resume_records, "worker_id": worker_id,
        }


async def _heartbeat_worker_lease(run_id: str, worker_id: str) -> None:
    while True:
        await asyncio.sleep(WORKER_HEARTBEAT_SECONDS)
        current_time = now()
        lease_until = (datetime.now(timezone.utc) + timedelta(seconds=WORKER_LEASE_SECONDS)).isoformat()
        try:
            with connect() as db:
                updated = db.execute(
                    "UPDATE run_worker_leases SET heartbeat_at=?, lease_until=? WHERE run_id=? AND worker_id=?",
                    (current_time, lease_until, run_id, worker_id),
                ).rowcount
                row = db.execute("SELECT status FROM runs WHERE id=?", (run_id,)).fetchone()
        except sqlite3.Error as exc:
            logger.error("Workflow worker heartbeat failed (run_id=%s, exception_type=%s)", run_id, type(exc).__name__)
            updated = 0
            row = None
        if updated != 1:
            # Stop work promptly if ownership is gone. An in-flight operation
            # remains uncertain, so its terminal state must not be reported as
            # a normal user cancellation.
            LEASE_LOST_RUNS.add(run_id)
            task = RUN_TASKS.get(run_id)
            if task and not task.done():
                task.cancel()
            return
        if row and row["status"] == "cancelling":
            task = RUN_TASKS.get(run_id)
            if task and not task.done():
                task.cancel()


class WorkflowBody(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: str = ""
    definition: dict[str, Any]


class RunBody(BaseModel):
    input: dict[str, Any] = Field(default_factory=dict)


class FeedbackBody(BaseModel):
    category: Literal["bug", "idea", "other"]
    message: str = Field(min_length=10, max_length=4000)

    @field_validator("message")
    @classmethod
    def feedback_message_must_have_content(cls, message: str) -> str:
        if not message.strip():
            raise ValueError("Feedback message cannot be blank.")
        return message


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _gemini_cost_settings() -> tuple[Decimal | None, Decimal | None, Decimal | None]:
    def read(name: str) -> Decimal | None:
        raw = os.getenv(name, "").strip()
        if not raw:
            return None
        try:
            value = Decimal(raw)
        except InvalidOperation as exc:
            raise RuntimeError(f"{name} must be a non-negative decimal number.") from exc
        if not value.is_finite() or value < 0:
            raise RuntimeError(f"{name} must be a non-negative finite decimal number.")
        return value

    input_rate = read("GEMINI_COST_INPUT_USD_PER_MILLION_TOKENS")
    output_rate = read("GEMINI_COST_OUTPUT_USD_PER_MILLION_TOKENS")
    daily_budget = read("GEMINI_DAILY_BUDGET_USD")
    if (input_rate is None) != (output_rate is None):
        raise RuntimeError("Configure both Gemini input and output token rates to enable cost estimates.")
    if daily_budget is not None and input_rate is None:
        raise RuntimeError("GEMINI_DAILY_BUDGET_USD requires both Gemini per-million-token cost rates.")
    return input_rate, output_rate, daily_budget


def _estimate_gemini_cost(input_tokens: int, output_tokens: int, input_rate: Decimal, output_rate: Decimal) -> Decimal:
    return (Decimal(input_tokens) * input_rate + Decimal(output_tokens) * output_rate) / Decimal(1_000_000)


def _reserve_api_request(user_id: str) -> None:
    epoch_seconds = int(datetime.now(timezone.utc).timestamp())
    window_start = epoch_seconds // 60
    retry_after = 60 - (epoch_seconds % 60)
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT request_count FROM api_rate_limits WHERE owner_id=? AND window_start=?",
            (user_id, window_start),
        ).fetchone()
        if row and row["request_count"] >= MAX_API_REQUESTS_PER_MINUTE:
            raise HTTPException(
                status_code=429,
                detail=f"Request limit reached: at most {MAX_API_REQUESTS_PER_MINUTE} API requests per minute.",
                headers={"Retry-After": str(retry_after)},
            )
        db.execute(
            "INSERT INTO api_rate_limits (owner_id, window_start, request_count) VALUES (?, ?, 1) "
            "ON CONFLICT(owner_id, window_start) DO UPDATE SET request_count=request_count+1",
            (user_id, window_start),
        )
        db.execute("DELETE FROM api_rate_limits WHERE window_start < ?", (window_start - 5,))


def authenticated_user(request: Request, authorization: str | None = Header(default=None)) -> str:
    user_id = authenticate_user(authorization)
    if request.url.path != "/api/health":
        _reserve_api_request(user_id)
    return user_id




@app.get("/api/health")
def health() -> dict[str, str]:
    try:
        with connect() as db:
            db.execute("SELECT 1").fetchone()
    except sqlite3.Error as exc:
        raise HTTPException(status_code=503, detail="Database unavailable.") from exc
    return {"status": "ok"}


@app.get("/api/session")
def session(user_id: str = Depends(authenticated_user)) -> dict[str, Any]:
    return {"user_id": user_id, "invite_only": bool(load_invite_tokens())}


@app.get("/api/node-types")
def node_types() -> dict[str, Any]:
    registry = workflow_executor.registry
    return {
        "available": list(registry.node_types),
        "unavailable": sorted(UNAVAILABLE),
        "providers": ["mock", *providers.names()],
        "definitions": [
            {
                "type": definition.type_id,
                "title": definition.title,
                "inputs": list(definition.input_handles),
                "outputs": list(definition.output_handles),
                "config_schema": definition.config_schema,
            }
            for definition in registry.definitions
        ],
    }


@app.get("/api/workflows")
def list_workflows(user_id: str = Depends(authenticated_user)) -> list[dict[str, Any]]:
    with connect() as db:
        rows = db.execute(
            "SELECT w.*, (SELECT r.status FROM runs r WHERE r.workflow_id=w.id ORDER BY r.started_at DESC, r.id DESC LIMIT 1) AS last_run_status, "
            "(SELECT r.started_at FROM runs r WHERE r.workflow_id=w.id ORDER BY r.started_at DESC, r.id DESC LIMIT 1) AS last_run_at "
            "FROM workflows w WHERE w.owner_id=? ORDER BY w.updated_at DESC",
            (user_id,),
        ).fetchall()
        versions = {row["workflow_id"]: row["version_number"] for row in db.execute("SELECT workflow_id, MAX(version_number) AS version_number FROM workflow_versions WHERE workflow_id IN (SELECT id FROM workflows WHERE owner_id=?) GROUP BY workflow_id", (user_id,))}
    return [{"id": r["id"], "name": r["name"], "description": r["description"], "definition": json.loads(r["definition"]), "created_at": r["created_at"], "updated_at": r["updated_at"], "current_version_number": versions.get(r["id"]), "last_run_status": r["last_run_status"], "last_run_at": r["last_run_at"]} for r in rows]


def _create_workflow(body: WorkflowBody, user_id: str) -> dict[str, Any]:
    workflow_id, stamp = str(uuid.uuid4()), now()
    with connect() as db:
        db.execute(
            "INSERT INTO workflows (id, name, description, definition, created_at, updated_at, owner_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (workflow_id, body.name, body.description, json.dumps(body.definition), stamp, stamp, user_id),
        )
        version_id, version_number = _create_workflow_version(db, workflow_id, body.definition, user_id, stamp)
    return {"id": workflow_id, "name": body.name, "description": body.description, "definition": body.definition, "created_at": stamp, "updated_at": stamp, "current_version_id": version_id, "current_version_number": version_number}


@app.post("/api/workflows")
def create_workflow(body: WorkflowBody, user_id: str = Depends(authenticated_user)) -> dict[str, Any]:
    return _create_workflow(body, user_id)


def _get_workflow(workflow_id: str, user_id: str) -> dict[str, Any]:
    with connect() as db:
        row = db.execute("SELECT * FROM workflows WHERE id=? AND owner_id=?", (workflow_id, user_id)).fetchone()
        version = db.execute("SELECT id, version_number FROM workflow_versions WHERE workflow_id=? ORDER BY version_number DESC LIMIT 1", (workflow_id,)).fetchone() if row else None
    if not row:
        raise HTTPException(404, "Workflow not found")
    return {"id": row["id"], "name": row["name"], "description": row["description"], "definition": json.loads(row["definition"]), "created_at": row["created_at"], "updated_at": row["updated_at"], "current_version_id": version["id"] if version else None, "current_version_number": version["version_number"] if version else None}


@app.get("/api/workflows/{workflow_id}")
def get_workflow(workflow_id: str, user_id: str = Depends(authenticated_user)) -> dict[str, Any]:
    return _get_workflow(workflow_id, user_id)


@app.get("/api/workflows/{workflow_id}/versions")
def list_workflow_versions(workflow_id: str, user_id: str = Depends(authenticated_user)) -> list[dict[str, Any]]:
    with connect() as db:
        if not db.execute("SELECT 1 FROM workflows WHERE id=? AND owner_id=?", (workflow_id, user_id)).fetchone():
            raise HTTPException(404, "Workflow not found")
        rows = db.execute("SELECT id, version_number, schema_version, created_at, created_by FROM workflow_versions WHERE workflow_id=? ORDER BY version_number DESC", (workflow_id,)).fetchall()
    return [dict(row) for row in rows]


@app.get("/api/workflows/{workflow_id}/versions/{version_id}")
def get_workflow_version(workflow_id: str, version_id: str, user_id: str = Depends(authenticated_user)) -> dict[str, Any]:
    with connect() as db:
        row = db.execute(
            "SELECT v.id, v.workflow_id, v.version_number, v.schema_version, v.definition_json, v.created_at, v.created_by "
            "FROM workflow_versions v JOIN workflows w ON w.id=v.workflow_id "
            "WHERE w.id=? AND w.owner_id=? AND v.id=?",
            (workflow_id, user_id, version_id),
        ).fetchone()
    if not row:
        raise HTTPException(404, "Workflow version not found")
    return {"id": row["id"], "workflow_id": row["workflow_id"], "version_number": row["version_number"], "schema_version": row["schema_version"], "definition": json.loads(row["definition_json"]), "created_at": row["created_at"], "created_by": row["created_by"]}


@app.patch("/api/workflows/{workflow_id}")
def update_workflow(workflow_id: str, body: WorkflowBody, user_id: str = Depends(authenticated_user)) -> dict[str, Any]:
    stamp = now()
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        current = db.execute("SELECT definition FROM workflows WHERE id=? AND owner_id=?", (workflow_id, user_id)).fetchone()
        if not current:
            raise HTTPException(404, "Workflow not found")
        changed_graph = json.loads(current["definition"]) != body.definition
        result = db.execute(
            "UPDATE workflows SET name=?, description=?, definition=?, updated_at=? WHERE id=? AND owner_id=?",
            (body.name, body.description, json.dumps(body.definition), stamp, workflow_id, user_id),
        )
        if not result.rowcount:
            raise HTTPException(404, "Workflow not found")
        if changed_graph:
            _create_workflow_version(db, workflow_id, body.definition, user_id, stamp)
    return _get_workflow(workflow_id, user_id)


@app.delete("/api/workflows/{workflow_id}")
def delete_workflow(workflow_id: str, user_id: str = Depends(authenticated_user)) -> dict[str, bool]:
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("SELECT 1 FROM workflows WHERE id=? AND owner_id=?", (workflow_id, user_id)).fetchone():
            raise HTTPException(404, "Workflow not found")
        active = db.execute("SELECT 1 FROM runs WHERE workflow_id=? AND status IN ('queued', 'running', 'waiting', 'cancelling') LIMIT 1", (workflow_id,)).fetchone()
        if active:
            raise HTTPException(409, "Cancel active runs before deleting this workflow.")
        db.execute("DELETE FROM run_jobs WHERE run_id IN (SELECT id FROM runs WHERE workflow_id=?)", (workflow_id,))
        db.execute("DELETE FROM run_versions WHERE run_id IN (SELECT id FROM runs WHERE workflow_id=?)", (workflow_id,))
        db.execute("DELETE FROM node_executions WHERE run_id IN (SELECT id FROM runs WHERE workflow_id=?)", (workflow_id,))
        db.execute("DELETE FROM runs WHERE workflow_id=?", (workflow_id,))
        db.execute("DELETE FROM workflow_versions WHERE workflow_id=?", (workflow_id,))
        db.execute("DELETE FROM workflows WHERE id=? AND owner_id=?", (workflow_id, user_id))
    return {"deleted": True}


@app.post("/api/workflows/{workflow_id}/duplicate")
def duplicate_workflow(workflow_id: str, user_id: str = Depends(authenticated_user)) -> dict[str, Any]:
    original = _get_workflow(workflow_id, user_id)
    body = WorkflowBody(name=f"{original['name']} copy", description=original["description"], definition=original["definition"])
    return _create_workflow(body, user_id)


@app.post("/api/workflows/{workflow_id}/validate")
def validate_workflow(workflow_id: str, user_id: str = Depends(authenticated_user)) -> dict[str, Any]:
    workflow = _get_workflow(workflow_id, user_id)
    errors = workflow_validator.validate(workflow["definition"])
    warnings = workflow_validator.warnings(workflow["definition"])
    return {"valid": not errors, "errors": errors, "warnings": warnings}


def gemini_calls_today() -> int:
    today = datetime.now(timezone.utc).date().isoformat()
    with connect() as db:
        return db.execute(
            "SELECT COUNT(*) FROM llm_call_usage WHERE provider='gemini' AND substr(requested_at, 1, 10)=?",
            (today,),
        ).fetchone()[0]


def reserve_gemini_call(run_id: str, model: str, max_input_tokens: int = 0, max_output_tokens: int = 0) -> None:
    """Atomically reserve call quota and a conservative estimated token cost."""
    if any(isinstance(value, bool) or not isinstance(value, int) or value < 0 for value in (max_input_tokens, max_output_tokens)):
        raise ValueError("Gemini token ceilings must be non-negative integers.")
    input_rate, output_rate, daily_budget = _gemini_cost_settings()
    reserved_cost = Decimal(0)
    if input_rate is not None and output_rate is not None:
        if max_input_tokens == 0 or max_output_tokens == 0:
            raise ValueError("Gemini cost reservations require input and output token ceilings.")
        reserved_cost = _estimate_gemini_cost(max_input_tokens, max_output_tokens, input_rate, output_rate)
    today = datetime.now(timezone.utc).date().isoformat()
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        run_owner = db.execute("SELECT owner_id FROM run_jobs WHERE run_id=?", (run_id,)).fetchone()
        owner_id = run_owner["owner_id"] if run_owner else "local"
        count = db.execute(
            "SELECT COUNT(*) FROM llm_call_usage WHERE provider='gemini' AND substr(requested_at, 1, 10)=?",
            (today,),
        ).fetchone()[0]
        if count >= MAX_GEMINI_CALLS_PER_UTC_DAY:
            raise HTTPException(429, detail=f"Test limit reached: at most {MAX_GEMINI_CALLS_PER_UTC_DAY} live Gemini calls per UTC day.")
        user_count = db.execute(
            "SELECT COUNT(*) FROM llm_call_usage WHERE provider='gemini' AND owner_id=? AND substr(requested_at, 1, 10)=?",
            (owner_id, today),
        ).fetchone()[0]
        if user_count >= MAX_GEMINI_CALLS_PER_USER_PER_UTC_DAY:
            raise HTTPException(429, detail=f"Your test limit is {MAX_GEMINI_CALLS_PER_USER_PER_UTC_DAY} live Gemini calls per UTC day.")
        if daily_budget is not None:
            spent = db.execute(
                "SELECT COALESCE(SUM(COALESCE(cost_usd, reserved_cost_usd)), 0) FROM llm_call_usage "
                "WHERE provider='gemini' AND substr(requested_at, 1, 10)=?",
                (today,),
            ).fetchone()[0]
            if Decimal(str(spent)) + reserved_cost > daily_budget:
                raise HTTPException(429, detail="Configured shared Gemini daily cost budget would be exceeded by this call.")
        db.execute(
            "INSERT INTO llm_call_usage (id, run_id, provider, model, requested_at, owner_id, reserved_cost_usd) VALUES (?, ?, 'gemini', ?, ?, ?, ?)",
            (str(uuid.uuid4()), run_id, model, now(), owner_id, float(reserved_cost)),
        )


def record_provider_usage(run_id: str, input_tokens: int | None, output_tokens: int | None) -> None:
    """Attach provider-reported usage to the latest unreported reservation for this run."""
    for value in (input_tokens, output_tokens):
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 0):
            raise ValueError("Provider token usage must be a non-negative integer or null.")
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        reservation = db.execute(
            "SELECT id, reserved_cost_usd FROM llm_call_usage WHERE run_id=? AND provider='gemini' AND usage_reported=0 ORDER BY rowid DESC LIMIT 1",
            (run_id,),
        ).fetchone()
        if reservation:
            input_rate, output_rate, _ = _gemini_cost_settings()
            if input_rate is None or output_rate is None:
                cost_usd = None
            elif input_tokens is None or output_tokens is None:
                cost_usd = reservation["reserved_cost_usd"]
            else:
                cost_usd = float(_estimate_gemini_cost(input_tokens, output_tokens, input_rate, output_rate))
            db.execute(
                "UPDATE llm_call_usage SET input_tokens=?, output_tokens=?, usage_reported=1, cost_usd=? WHERE id=?",
                (input_tokens, output_tokens, cost_usd, reservation["id"]),
            )


@app.get("/api/usage")
def get_usage(user_id: str = Depends(authenticated_user)) -> dict[str, Any]:
    today = datetime.now(timezone.utc).date().isoformat()
    input_rate, output_rate, daily_budget = _gemini_cost_settings()
    pricing_configured = input_rate is not None and output_rate is not None
    with connect() as db:
        user = db.execute(
            "SELECT COUNT(*) AS attempts, COALESCE(SUM(input_tokens), 0) AS input_tokens, "
            "COALESCE(SUM(output_tokens), 0) AS output_tokens, SUM(usage_reported) AS reported_calls "
            ", SUM(CASE WHEN input_tokens IS NOT NULL OR output_tokens IS NOT NULL THEN 1 ELSE 0 END) AS tokenized_calls "
            "FROM llm_call_usage WHERE owner_id=? AND provider='gemini' AND substr(requested_at, 1, 10)=?",
            (user_id, today),
        ).fetchone()
        global_calls = db.execute(
            "SELECT COUNT(*) FROM llm_call_usage WHERE provider='gemini' AND substr(requested_at, 1, 10)=?",
            (today,),
        ).fetchone()[0]
        user_cost = db.execute(
            "SELECT COALESCE(SUM(COALESCE(cost_usd, reserved_cost_usd)), 0) FROM llm_call_usage "
            "WHERE owner_id=? AND provider='gemini' AND substr(requested_at, 1, 10)=?",
            (user_id, today),
        ).fetchone()[0]
        global_cost = db.execute(
            "SELECT COALESCE(SUM(COALESCE(cost_usd, reserved_cost_usd)), 0) FROM llm_call_usage "
            "WHERE provider='gemini' AND substr(requested_at, 1, 10)=?",
            (today,),
        ).fetchone()[0]
    return {
        "utc_date": today,
        "provider": "gemini",
        "user_attempts": user["attempts"],
        "user_daily_call_limit": MAX_GEMINI_CALLS_PER_USER_PER_UTC_DAY,
        "user_calls_remaining": max(0, MAX_GEMINI_CALLS_PER_USER_PER_UTC_DAY - user["attempts"]),
        "user_reported_calls": user["reported_calls"] or 0,
        "tokenized_calls": user["tokenized_calls"] or 0,
        "input_tokens": user["input_tokens"],
        "output_tokens": user["output_tokens"],
        "global_attempts": global_calls,
        "global_daily_call_limit": MAX_GEMINI_CALLS_PER_UTC_DAY,
        "global_calls_remaining": max(0, MAX_GEMINI_CALLS_PER_UTC_DAY - global_calls),
        "cost_estimate": user_cost if pricing_configured else None,
        "global_cost_estimate": global_cost if pricing_configured else None,
        "daily_budget_usd": float(daily_budget) if daily_budget is not None else None,
        "daily_budget_remaining_usd": max(0.0, float(daily_budget) - global_cost) if daily_budget is not None else None,
    }


@app.get("/api/feedback")
def list_feedback(user_id: str = Depends(authenticated_user)) -> list[dict[str, str]]:
    with connect() as db:
        rows = db.execute(
            "SELECT id, category, message, created_at FROM feedback WHERE owner_id=? ORDER BY created_at DESC, id DESC LIMIT 50",
            (user_id,),
        ).fetchall()
    return [dict(row) for row in rows]


@app.post("/api/feedback", status_code=201)
def submit_feedback(body: FeedbackBody, user_id: str = Depends(authenticated_user)) -> dict[str, str]:
    feedback_id, created = str(uuid.uuid4()), now()
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        count = db.execute(
            "SELECT COUNT(*) FROM feedback WHERE owner_id=? AND substr(created_at, 1, 10)=?",
            (user_id, datetime.now(timezone.utc).date().isoformat()),
        ).fetchone()[0]
        if count >= MAX_FEEDBACK_PER_USER_PER_UTC_DAY:
            raise HTTPException(429, "Daily feedback limit reached.")
        db.execute(
            "INSERT INTO feedback (id, owner_id, category, message, created_at) VALUES (?, ?, ?, ?, ?)",
            (feedback_id, user_id, body.category, body.message.strip(), created),
        )
    return {"id": feedback_id, "category": body.category, "created_at": created}


@app.delete("/api/feedback/{feedback_id}")
def delete_feedback(feedback_id: str, user_id: str = Depends(authenticated_user)) -> dict[str, bool]:
    with connect() as db:
        deleted = db.execute(
            "DELETE FROM feedback WHERE id=? AND owner_id=?",
            (feedback_id, user_id),
        )
    if not deleted.rowcount:
        raise HTTPException(404, "Feedback not found")
    return {"deleted": True}


@app.get("/api/workflows/{workflow_id}/runs")
def list_workflow_runs(workflow_id: str, limit: int = 20, offset: int = 0, user_id: str = Depends(authenticated_user)) -> list[dict[str, Any]]:
    if limit < 1 or limit > 100:
        raise HTTPException(422, "Run history limit must be between 1 and 100.")
    if offset < 0 or offset > 10000:
        raise HTTPException(422, "Run history offset must be between 0 and 10000.")
    with connect() as db:
        if not db.execute("SELECT 1 FROM workflows WHERE id=? AND owner_id=?", (workflow_id, user_id)).fetchone():
            raise HTTPException(404, "Workflow not found")
        rows = db.execute(
            "SELECT r.id, r.status, r.input_json, r.output_json, r.error_json, r.started_at, r.completed_at, "
            "v.id AS workflow_version_id, v.version_number AS workflow_version_number "
            "FROM runs r LEFT JOIN run_versions rv ON rv.run_id=r.id LEFT JOIN workflow_versions v ON v.id=rv.workflow_version_id "
            "WHERE r.workflow_id=? ORDER BY r.started_at DESC, r.id DESC LIMIT ? OFFSET ?",
            (workflow_id, limit, offset),
        ).fetchall()
    return [{
        "id": row["id"], "workflow_id": workflow_id, "status": row["status"],
        "input": json.loads(row["input_json"]),
        "output": json.loads(row["output_json"]) if row["output_json"] else None,
        "error": json.loads(row["error_json"]) if row["error_json"] else None,
        "workflow_version_id": row["workflow_version_id"], "workflow_version_number": row["workflow_version_number"],
        "started_at": row["started_at"], "completed_at": row["completed_at"],
    } for row in rows]


@app.delete("/api/workflows/{workflow_id}/runs")
def delete_workflow_runs(workflow_id: str, user_id: str = Depends(authenticated_user)) -> dict[str, int]:
    """Delete a user's persisted run inputs, outputs, logs, and node results."""
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("SELECT 1 FROM workflows WHERE id=? AND owner_id=?", (workflow_id, user_id)).fetchone():
            raise HTTPException(404, "Workflow not found")
        active = db.execute(
            "SELECT 1 FROM runs WHERE workflow_id=? AND status IN ('queued', 'running', 'waiting', 'cancelling') LIMIT 1",
            (workflow_id,),
        ).fetchone()
        if active:
            raise HTTPException(409, "Cancel active runs before deleting run history.")
        run_ids = [row[0] for row in db.execute("SELECT id FROM runs WHERE workflow_id=?", (workflow_id,)).fetchall()]
        if run_ids:
            placeholders = ",".join("?" for _ in run_ids)
            db.execute(f"DELETE FROM run_jobs WHERE run_id IN ({placeholders})", run_ids)
            db.execute(f"DELETE FROM run_versions WHERE run_id IN ({placeholders})", run_ids)
            db.execute(f"DELETE FROM node_executions WHERE run_id IN ({placeholders})", run_ids)
        deleted = db.execute("DELETE FROM runs WHERE workflow_id=?", (workflow_id,)).rowcount
    return {"deleted_runs": deleted}


def persist_node_execution(run_id: str, record: dict[str, Any], worker_id: str) -> None:
    values = (
        record["node_name"], record["status"], json.dumps(record["inputs"]), json.dumps(record["outputs"]),
        json.dumps(record.get("error")) if record.get("error") else None, json.dumps(record["logs"]),
        record["duration_ms"], json.dumps(record.get("provider_metadata")) if record.get("provider_metadata") else None,
    )
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        current_time = now()
        lease_until = (datetime.now(timezone.utc) + timedelta(seconds=WORKER_LEASE_SECONDS)).isoformat()
        lease = db.execute(
            "UPDATE run_worker_leases SET heartbeat_at=?, lease_until=? WHERE run_id=? AND worker_id=?",
            (current_time, lease_until, run_id, worker_id),
        )
        if lease.rowcount != 1:
            raise RuntimeError("Workflow worker lease was lost; node execution stopped to prevent duplicate side effects.")
        existing = db.execute("SELECT id FROM node_executions WHERE run_id=? AND node_id=? ORDER BY rowid LIMIT 1", (run_id, record["node_id"])).fetchone()
        if existing:
            db.execute(
                "UPDATE node_executions SET node_name=?, status=?, input_json=?, output_json=?, error_json=?, logs=?, duration_ms=?, provider_metadata_json=? WHERE id=?",
                (*values, existing["id"]),
            )
        else:
            db.execute(
                "INSERT INTO node_executions (id, run_id, node_id, node_name, status, input_json, output_json, error_json, logs, duration_ms, provider_metadata_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (str(uuid.uuid4()), run_id, record["node_id"], *values),
            )


def _finish_run(run_id: str, worker_id: str, status: str, *, output: Any = None, error: dict[str, Any] | None = None) -> bool:
    completed = now()
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        uncertain_nodes = []
        if status in {"failed", "cancelled", "queued"}:
            uncertain_nodes = db.execute(
                "SELECT id, logs FROM node_executions WHERE run_id=? AND status IN ('running', 'cancelled')",
                (run_id,),
            ).fetchall()
            if uncertain_nodes:
                status = "interrupted"
                output = None
                error = {"message": "The run stopped while a node was in progress. Its external side effects may have completed; review them manually before starting another run. The node was not retried."}
        update = db.execute(
            "UPDATE runs SET status=?, output_json=?, error_json=?, completed_at=? WHERE id=? "
            "AND EXISTS (SELECT 1 FROM run_worker_leases WHERE run_id=? AND worker_id=?)",
            (status, json.dumps(output) if output is not None else None, json.dumps(error) if error else None, None if status == "queued" else completed, run_id, run_id, worker_id),
        )
        if update.rowcount != 1:
            return False
        if status == "interrupted":
            for node in uncertain_nodes or db.execute(
                "SELECT id, logs FROM node_executions WHERE run_id=? AND status IN ('running', 'cancelled')",
                (run_id,),
            ).fetchall():
                logs = json.loads(node["logs"])
                message = "Interrupted while the node was in progress; it was not retried."
                if message not in logs:
                    logs.append(message)
                db.execute(
                    "UPDATE node_executions SET status='interrupted', error_json=?, logs=? WHERE id=?",
                    (json.dumps(error or {"message": "Run was interrupted."}), json.dumps(logs), node["id"]),
                )
        db.execute("DELETE FROM run_worker_leases WHERE run_id=? AND worker_id=?", (run_id, worker_id))
        if status in {"succeeded", "failed", "cancelled"}:
            db.execute("DELETE FROM run_jobs WHERE run_id=?", (run_id,))
        return True


async def execute_run_background(
    workflow_id: str, graph: dict[str, Any], run_input: dict[str, Any], run_id: str,
    user_id: str, resume_records: list[dict[str, Any]], worker_id: str,
) -> None:
    heartbeat = asyncio.create_task(_heartbeat_worker_lease(run_id, worker_id))
    try:
        with connect() as db:
            db.execute(
                "UPDATE runs SET status='running' WHERE id=? AND status IN ('queued', 'running') "
                "AND EXISTS (SELECT 1 FROM run_worker_leases WHERE run_id=? AND worker_id=?)",
                (run_id, run_id, worker_id),
            )
        result, _ = await asyncio.wait_for(
            workflow_executor.execute(
                graph, run_input, run_id,
                lambda record: _persist_progress(run_id, record, worker_id),
                reserve_gemini_call,
                user_id=user_id,
                resume_records=resume_records,
                record_provider_usage=record_provider_usage,
            ),
            timeout=MAX_RUN_SECONDS,
        )
        if len(json.dumps(result)) > MAX_OUTPUT_BYTES:
            raise ValueError("Run output exceeds the size limit.")
        _finish_run(run_id, worker_id, "succeeded", output=result)
    except asyncio.CancelledError:
        with connect() as db:
            row = db.execute("SELECT status FROM runs WHERE id=?", (run_id,)).fetchone()
        if run_id in LEASE_LOST_RUNS:
            LEASE_LOST_RUNS.discard(run_id)
            _finish_run(run_id, worker_id, "interrupted", error={"message": "The worker lost its heartbeat lease and stopped executing. An in-progress side effect may have completed; review it manually. The node was not retried."})
        elif SHUTTING_DOWN and (not row or row["status"] != "cancelling"):
            # _finish_run preserves queued work at a clean node boundary and
            # upgrades it to interrupted if a node was persisted in-flight.
            _finish_run(run_id, worker_id, "queued")
        else:
            _finish_run(run_id, worker_id, "cancelled", error={"message": "Run cancelled by user."})
    except TimeoutError:
        _finish_run(run_id, worker_id, "failed", error={"message": f"Workflow exceeded the {MAX_RUN_SECONDS}-second execution limit."})
    except Exception as exc:
        # Prefer the node's persisted, reviewed error; arbitrary exceptions can
        # include local paths, request data, or secrets.
        logger.error("Workflow execution failed (run_id=%s, exception_type=%s)", run_id, type(exc).__name__)
        records = getattr(exc, "execution_records", [])
        failed = next((record for record in reversed(records) if record.get("status") == "failed"), None)
        safe_error = failed.get("error") if failed else None
        _finish_run(run_id, worker_id, "failed", error=safe_error or {"message": "Workflow run failed due to an internal error. Check backend logs."})
    finally:
        heartbeat.cancel()
        await asyncio.gather(heartbeat, return_exceptions=True)
        RUN_TASKS.pop(run_id, None)


async def _persist_progress(run_id: str, record: dict[str, Any], worker_id: str) -> None:
    persist_node_execution(run_id, record, worker_id)
    with connect() as db:
        db.execute("UPDATE runs SET status='running' WHERE id=? AND status='queued'", (run_id,))


@app.post("/api/workflows/{workflow_id}/runs", status_code=202)
async def run_workflow(workflow_id: str, body: RunBody, user_id: str = Depends(authenticated_user)) -> dict[str, Any]:
    workflow = _get_workflow(workflow_id, user_id)
    graph = workflow["definition"]
    errors = workflow_validator.validate(graph)
    if errors:
        raise HTTPException(422, detail={"message": "Workflow validation failed", "errors": errors})
    run_input, input_errors = workflow_validator.prepare_input(graph, body.input)
    if input_errors:
        raise HTTPException(422, detail={"message": "Workflow input is invalid", "errors": input_errors})
    live_gemini = any(node.get("type") == "agent" or (node.get("type") == "llm" and node.get("data", {}).get("config", {}).get("provider", "gemini") == "gemini") for node in normalize_graph(graph).get("nodes", []))
    if live_gemini and gemini_calls_today() >= MAX_GEMINI_CALLS_PER_UTC_DAY:
        raise HTTPException(429, detail=f"Test limit reached: at most {MAX_GEMINI_CALLS_PER_UTC_DAY} live Gemini calls per UTC day.")
    if live_gemini:
        with connect() as db:
            user_calls = db.execute(
                "SELECT COUNT(*) FROM llm_call_usage WHERE provider='gemini' AND owner_id=? AND substr(requested_at, 1, 10)=?",
                (user_id, datetime.now(timezone.utc).date().isoformat()),
            ).fetchone()[0]
        if user_calls >= MAX_GEMINI_CALLS_PER_USER_PER_UTC_DAY:
            raise HTTPException(429, detail=f"Your test limit is {MAX_GEMINI_CALLS_PER_USER_PER_UTC_DAY} live Gemini calls per UTC day.")
    run_id, started = str(uuid.uuid4()), now()
    utc_day = datetime.now(timezone.utc).date().isoformat()
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        active_runs = db.execute(
            "SELECT COUNT(*) FROM runs JOIN workflows ON workflows.id=runs.workflow_id "
            "WHERE workflows.owner_id=? AND runs.status IN ('queued', 'running', 'cancelling')",
            (user_id,),
        ).fetchone()[0]
        if active_runs >= MAX_ACTIVE_RUNS_PER_USER:
            raise HTTPException(429, detail=f"At most {MAX_ACTIVE_RUNS_PER_USER} workflow runs may be active per user.")
        daily_runs = db.execute(
            "SELECT COUNT(*) FROM runs JOIN workflows ON workflows.id=runs.workflow_id "
            "WHERE workflows.owner_id=? AND substr(runs.started_at, 1, 10)=?",
            (user_id, utc_day),
        ).fetchone()[0]
        if daily_runs >= MAX_RUNS_PER_USER_PER_UTC_DAY:
            raise HTTPException(429, detail=f"Daily run limit reached: at most {MAX_RUNS_PER_USER_PER_UTC_DAY} workflow runs per user per UTC day.")
        db.execute("INSERT INTO runs VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (run_id, workflow_id, "queued", json.dumps(run_input), None, None, started, None))
        db.execute("INSERT INTO run_jobs VALUES (?, ?, ?, ?)", (run_id, user_id, json.dumps(graph), started))
        version = _find_workflow_version(db, workflow_id, graph)
        if version is None:
            version_id, _ = _create_workflow_version(db, workflow_id, graph, user_id, started)
        else:
            version_id = version["id"]
        db.execute("INSERT INTO run_versions (run_id, workflow_version_id) VALUES (?, ?)", (run_id, version_id))
    _dispatch_available_jobs()
    return _get_run(run_id, user_id)


@app.post("/api/runs/{run_id}/cancel")
async def cancel_run(run_id: str, user_id: str = Depends(authenticated_user)) -> dict[str, Any]:
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT runs.status FROM runs JOIN workflows ON workflows.id=runs.workflow_id WHERE runs.id=? AND workflows.owner_id=?",
            (run_id, user_id),
        ).fetchone()
        if not row:
            raise HTTPException(404, "Run not found")
        if row["status"] not in {"queued", "running"}:
            raise HTTPException(409, f"Run is already {row['status']} and cannot be cancelled.")
        task = RUN_TASKS.get(run_id)
        if task is None:
            lease = db.execute("SELECT lease_until FROM run_worker_leases WHERE run_id=?", (run_id,)).fetchone()
            if not lease or lease["lease_until"] <= now():
                raise HTTPException(409, "This run has no live worker lease and is awaiting recovery.")
        db.execute("UPDATE runs SET status='cancelling' WHERE id=? AND status IN ('queued', 'running')", (run_id,))
        if task is not None:
            task.cancel()
    return _get_run(run_id, user_id)


def _get_run(run_id: str, user_id: str) -> dict[str, Any]:
    with connect() as db:
        row = db.execute(
            "SELECT runs.*, workflow_versions.id AS workflow_version_id, workflow_versions.version_number AS workflow_version_number "
            "FROM runs JOIN workflows ON workflows.id=runs.workflow_id "
            "LEFT JOIN run_versions ON run_versions.run_id=runs.id "
            "LEFT JOIN workflow_versions ON workflow_versions.id=run_versions.workflow_version_id "
            "WHERE runs.id=? AND workflows.owner_id=?",
            (run_id, user_id),
        ).fetchone()
        if not row:
            raise HTTPException(404, "Run not found")
        nodes = db.execute("SELECT * FROM node_executions WHERE run_id=? ORDER BY rowid", (run_id,)).fetchall()
    return {"id": row["id"], "workflow_id": row["workflow_id"], "workflow_version_id": row["workflow_version_id"], "workflow_version_number": row["workflow_version_number"], "status": row["status"], "input": json.loads(row["input_json"]), "output": json.loads(row["output_json"]) if row["output_json"] else None, "error": json.loads(row["error_json"]) if row["error_json"] else None, "started_at": row["started_at"], "completed_at": row["completed_at"], "nodes": [{"node_id": n["node_id"], "node_name": n["node_name"], "status": n["status"], "inputs": json.loads(n["input_json"]), "outputs": json.loads(n["output_json"]) if n["output_json"] else None, "error": json.loads(n["error_json"]) if n["error_json"] else None, "logs": json.loads(n["logs"]), "duration_ms": n["duration_ms"], "provider_metadata": json.loads(n["provider_metadata_json"]) if n["provider_metadata_json"] else None} for n in nodes]}


@app.get("/api/runs/{run_id}")
def get_run(run_id: str, user_id: str = Depends(authenticated_user)) -> dict[str, Any]:
    return _get_run(run_id, user_id)


@app.get("/api/runs/{run_id}/events")
async def stream_run_events(run_id: str, user_id: str = Depends(authenticated_user)) -> StreamingResponse:
    # Check ownership before opening the long-lived response. Every subsequent
    # read goes through the same owner-scoped lookup in case data is deleted.
    initial = _get_run(run_id, user_id)
    _reserve_run_event_stream(user_id)

    async def events() -> AsyncIterator[str]:
        previous: str | None = None
        heartbeat_seconds = 0
        current = initial
        while True:
            payload = json.dumps(current, separators=(",", ":"))
            if payload != previous:
                yield f"event: run\ndata: {payload}\n\n"
                previous = payload
            if current["status"] in {"succeeded", "failed", "cancelled", "interrupted"}:
                return
            await asyncio.sleep(0.25)
            heartbeat_seconds += 0.25
            if heartbeat_seconds >= 10:
                yield ": heartbeat\n\n"
                heartbeat_seconds = 0
            current = _get_run(run_id, user_id)

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        background=BackgroundTask(_release_run_event_stream, user_id),
    )
