from __future__ import annotations

import json
import re
import os
import sqlite3
import time
import uuid
from collections import defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from .providers.registry import providers

DB_PATH = Path(os.getenv("WORKFLOW_DB", str(Path(__file__).resolve().parents[1] / "workflow.db")))
MAX_NODES = 50
MAX_OUTPUT_BYTES = 256_000
SUPPORTED = {"input", "mock_llm", "llm", "condition", "loop", "python", "output"}
UNAVAILABLE = {"agent", "http"}
PYTHON_OPERATIONS = {"uppercase", "lowercase", "trim", "word_count", "length", "json_get", "sum", "join", "split"}
MAX_LOOP_ITERATIONS = 20
MAX_OUTPUT_TOKENS = 256
MAX_GEMINI_CALLS_PER_UTC_DAY = 15
MAX_GEMINI_MODEL = "gemini-3.8-flash"
MAX_PROMPT_CHARS = 2000
MAX_SYSTEM_PROMPT_CHARS = 500


def connect() -> sqlite3.Connection:
    db = sqlite3.connect(DB_PATH)
    db.row_factory = sqlite3.Row
    return db


def init_db() -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with connect() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS workflows (
          id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
          definition TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS runs (
          id TEXT PRIMARY KEY, workflow_id TEXT NOT NULL, status TEXT NOT NULL,
          input_json TEXT NOT NULL, output_json TEXT, error_json TEXT,
          started_at TEXT NOT NULL, completed_at TEXT
        );
        CREATE TABLE IF NOT EXISTS llm_call_usage (
          id TEXT PRIMARY KEY, run_id TEXT NOT NULL, provider TEXT NOT NULL,
          model TEXT NOT NULL, requested_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS node_executions (
          id TEXT PRIMARY KEY, run_id TEXT NOT NULL, node_id TEXT NOT NULL,
          node_name TEXT NOT NULL, status TEXT NOT NULL, input_json TEXT NOT NULL,
          output_json TEXT, error_json TEXT, logs TEXT NOT NULL, duration_ms INTEGER NOT NULL,
          provider_metadata_json TEXT
        );
        """)
        columns = {row["name"] for row in db.execute("PRAGMA table_info(node_executions)").fetchall()}
        if "provider_metadata_json" not in columns:
            db.execute("ALTER TABLE node_executions ADD COLUMN provider_metadata_json TEXT")


app = FastAPI(title="Visual Workflow API", version="0.1.0")
app.add_middleware(CORSMiddleware, allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"], allow_methods=["*"], allow_headers=["*"])


@app.on_event("startup")
def startup() -> None:
    init_db()


class WorkflowBody(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: str = ""
    definition: dict[str, Any]


class RunBody(BaseModel):
    input: dict[str, Any] = Field(default_factory=dict)


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize_graph(graph: dict[str, Any]) -> dict[str, Any]:
    """Normalize legacy React Flow card/handle defaults to the runtime contract."""
    normalized = dict(graph)
    normalized_nodes = [
        {**node, "type": node.get("data", {}).get("kind")}
        if node.get("type") == "workflow" and node.get("data", {}).get("kind")
        else node
        for node in graph.get("nodes", [])
    ]
    node_by_id = {node.get("id"): node for node in normalized_nodes}
    default_outputs = {"input": "value", "mock_llm": "text", "llm": "text", "loop": "value"}
    normalized["nodes"] = normalized_nodes
    normalized["edges"] = [
        {
            **edge,
            "sourceHandle": edge.get("sourceHandle") or default_outputs.get(node_by_id.get(edge.get("source"), {}).get("type")),
            "targetHandle": edge.get("targetHandle") or "input",
        }
        for edge in graph.get("edges", [])
    ]
    return normalized


def _input_type_matches(value: Any, field_type: str) -> bool:
    if field_type == "string":
        return isinstance(value, str)
    if field_type == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if field_type == "boolean":
        return isinstance(value, bool)
    if field_type == "json":
        return True
    return False


def prepare_run_input(graph: dict[str, Any], supplied: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    graph = normalize_graph(graph)
    input_nodes = [node for node in graph.get("nodes", []) if node.get("type") == "input"]
    if not input_nodes:
        return supplied, []
    fields = input_nodes[0].get("data", {}).get("config", {}).get("fields", [])
    if not fields:
        return supplied, []  # Backwards compatibility for untyped v1 workflows.
    errors: list[str] = []
    field_names = {field.get("name") for field in fields}
    for extra in sorted(set(supplied) - field_names):
        errors.append(f"Unexpected input field '{extra}'.")
    normalized: dict[str, Any] = {}
    for field in fields:
        name = field["name"]
        if name in supplied:
            value = supplied[name]
        elif "default" in field:
            value = field["default"]
        elif field.get("required", False):
            errors.append(f"Input field '{name}' is required.")
            continue
        else:
            continue
        if field.get("required", False) and isinstance(value, str) and not value.strip():
            errors.append(f"Input field '{name}' cannot be empty.")
            continue
        if not _input_type_matches(value, field["type"]):
            errors.append(f"Input field '{name}' must be a {field['type']}.")
            continue
        normalized[name] = value
    return normalized, errors


def validate_graph(graph: dict[str, Any]) -> list[str]:
    graph = normalize_graph(graph)
    errors: list[str] = []
    nodes = graph.get("nodes", [])
    edges = graph.get("edges", [])
    if not isinstance(nodes, list) or not nodes:
        return ["Add at least one node."]
    if len(nodes) > MAX_NODES:
        errors.append(f"A workflow may contain at most {MAX_NODES} nodes.")
    ids = [str(n.get("id", "")) for n in nodes]
    if len(ids) != len(set(ids)):
        errors.append("Node IDs must be unique.")
    node_ids = set(ids)
    indegree = {node_id: 0 for node_id in node_ids}
    adjacency: dict[str, list[str]] = defaultdict(list)
    for node in nodes:
        kind = node.get("type")
        if kind not in SUPPORTED:
            label = "unavailable" if kind in UNAVAILABLE else "unknown"
            errors.append(f"Node '{node.get('data', {}).get('label', node.get('id'))}' has {label} type '{kind}'.")
    node_by_id = {str(node.get("id")): node for node in nodes}
    valid_handles = {
        "input": {"value"}, "mock_llm": {"text"}, "llm": {"text"},
        "condition": {"true", "false"}, "loop": {"value"}, "output": set(),
    }
    for edge in edges:
        source, target = edge.get("source"), edge.get("target")
        if source not in node_ids or target not in node_ids:
            errors.append("Every edge must connect existing nodes.")
            continue
        source_type = node_by_id[source].get("type")
        source_handle = edge.get("sourceHandle")
        if source_handle and source_type in valid_handles and source_handle not in valid_handles[source_type]:
            errors.append(f"Edge from '{source}' uses invalid output '{source_handle}'.")
        if source_type == "condition" and source_handle not in {"true", "false"}:
            errors.append(f"Condition node '{source}' connections must use the true or false output.")
        adjacency[source].append(target)
        indegree[target] += 1
    for node in nodes:
        kind = node.get("type")
        config = node.get("data", {}).get("config", {})
        if kind == "input":
            fields = config.get("fields", [])
            if not isinstance(fields, list):
                errors.append(f"Input node '{node.get('id')}' fields must be a list.")
            else:
                names: set[str] = set()
                for field in fields:
                    if not isinstance(field, dict):
                        errors.append(f"Input node '{node.get('id')}' contains an invalid field definition.")
                        continue
                    field_name = field.get("name", "")
                    if not isinstance(field_name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", field_name):
                        errors.append(f"Input node '{node.get('id')}' field names must start with a letter or underscore and contain only letters, digits, or underscores.")
                        continue
                    if field_name in names:
                        errors.append(f"Input node '{node.get('id')}' has duplicate field '{field_name}'.")
                    names.add(field_name)
                    if not isinstance(field.get("required", False), bool):
                        errors.append(f"Input field '{field_name}' required must be a boolean.")
                    field_type = field.get("type", "string")
                    if not isinstance(field_type, str) or field_type not in {"string", "number", "boolean", "json"}:
                        errors.append(f"Input field '{field_name}' has unsupported type '{field_type}'.")
                    if "default" in field and not _input_type_matches(field["default"], field_type):
                        errors.append(f"Input field '{field_name}' default must be a {field_type}.")
        if kind == "llm" and config.get("provider", "gemini") not in providers.names():
            errors.append(f"Node '{node.get('data', {}).get('label', node.get('id'))}' uses an unknown provider.")
        python_operation = config.get("operation", "uppercase")
        if kind == "python" and (not isinstance(python_operation, str) or python_operation not in PYTHON_OPERATIONS):
            errors.append(f"Python node '{node.get('id')}' has an unsupported operation.")
        condition_operator = config.get("operator", "eq")
        if kind == "condition" and (not isinstance(condition_operator, str) or condition_operator not in {"eq", "neq", "gt", "gte", "lt", "lte", "truthy", "falsy", "exists"}):
            errors.append(f"Condition node '{node.get('id')}' uses an unsupported comparison.")
        if kind == "loop":
            limit = config.get("max_iterations", 3)
            if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1 or limit > MAX_LOOP_ITERATIONS:
                errors.append(f"Loop node '{node.get('id')}' must set max_iterations between 1 and {MAX_LOOP_ITERATIONS}.")
    if sum(node.get("type") == "input" for node in nodes) > 1:
        errors.append("A workflow may have only one Input node.")
    live_llm_nodes = [node for node in nodes if node.get("type") == "llm"]
    if len(live_llm_nodes) > 1:
        errors.append("Test mode allows at most one live LLM node per workflow run.")
    for node in live_llm_nodes:
        config = node.get("data", {}).get("config", {})
        if config.get("provider", "gemini") == "gemini" and config.get("model", MAX_GEMINI_MODEL) != MAX_GEMINI_MODEL:
            errors.append(f"Test mode is restricted to the {MAX_GEMINI_MODEL} model.")
    queue = deque(node_id for node_id, degree in indegree.items() if degree == 0)
    seen = 0
    while queue:
        current = queue.popleft()
        seen += 1
        for target in adjacency[current]:
            indegree[target] -= 1
            if indegree[target] == 0:
                queue.append(target)
    if seen != len(node_ids):
        errors.append("Cycles are not supported. Use the bounded Loop node to process a collection.")
    if not any(n.get("type") == "input" for n in nodes):
        errors.append("Add an Input node.")
    if not any(n.get("type") == "output" for n in nodes):
        errors.append("Add an Output node.")
    return errors


_TEMPLATE = re.compile(r"{{\s*([^{}]+)\s*}}")


def resolve(value: Any, outputs: dict[str, dict[str, Any]], extra: dict[str, Any] | None = None, strict: bool = False) -> Any:
    if isinstance(value, str):
        matches = list(_TEMPLATE.finditer(value))
        if len(matches) == 1 and matches[0].span() == (0, len(value)):
            result = _resolve_path(matches[0].group(1).strip(), outputs, extra)
            if strict and (result is None or isinstance(result, str) and not result.strip()):
                raise ValueError(f"Prompt reference '{{{{{matches[0].group(1).strip()}}}}}' has no value. Check the connected node ID and field name.")
            return result

        def replace(match: re.Match[str]) -> str:
            result = _resolve_path(match.group(1).strip(), outputs, extra)
            if result is None or isinstance(result, str) and not result.strip():
                if strict:
                    raise ValueError(f"Prompt reference '{{{{{match.group(1).strip()}}}}}' has no value. Check the connected node ID and field name.")
                return ""
            if isinstance(result, (dict, list)):
                return json.dumps(result, ensure_ascii=False)
            return str(result)
        return _TEMPLATE.sub(replace, value)
    if isinstance(value, dict):
        return {k: resolve(v, outputs, extra, strict) for k, v in value.items()}
    if isinstance(value, list):
        return [resolve(v, outputs, extra, strict) for v in value]
    return value


def _resolve_path(path: str, outputs: dict[str, dict[str, Any]], extra: dict[str, Any] | None) -> Any:
    parts = path.split(".")
    if parts[0] in (extra or {}):
        result: Any = (extra or {})[parts[0]]
        parts = parts[1:]
    elif len(parts) >= 3 and parts[0] == "nodes":
        result = outputs.get(parts[1], {})
        parts = parts[2:]
    else:
        return "{{" + path + "}}"
    for part in parts:
        if isinstance(result, dict):
            result = result.get(part)
        elif isinstance(result, list) and part.isdigit() and int(part) < len(result):
            result = result[int(part)]
        else:
            return None
    return result


def _condition_passes(value: Any, config: dict[str, Any]) -> bool:
    operator = config.get("operator", "eq")
    expected = config.get("value", config.get("equals", True))
    path = config.get("path", "")
    if path:
        for segment in str(path).split("."):
            value = value.get(segment) if isinstance(value, dict) else None
    if operator == "exists":
        return value is not None
    if operator == "truthy":
        return bool(value)
    if operator == "falsy":
        return not bool(value)
    if operator == "eq":
        return value == expected
    if operator == "neq":
        return value != expected
    if operator in {"gt", "gte", "lt", "lte"}:
        try:
            left, right = float(value), float(expected)
        except (TypeError, ValueError):
            return False
        return {"gt": left > right, "gte": left >= right, "lt": left < right, "lte": left <= right}[operator]
    return False


async def execute(graph: dict[str, Any], supplied: dict[str, Any], run_id: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    graph = normalize_graph(graph)
    nodes = graph["nodes"]
    edges = graph.get("edges", [])
    by_id = {n["id"]: n for n in nodes}
    incoming: dict[str, list[tuple[int, dict[str, Any]]]] = defaultdict(list)
    outgoing: dict[str, list[tuple[int, dict[str, Any]]]] = defaultdict(list)
    for index, edge in enumerate(edges):
        incoming[edge["target"]].append((index, edge))
        outgoing[edge["source"]].append((index, edge))
    indegree = {n["id"]: len(incoming[n["id"]]) for n in nodes}
    queue = deque(n["id"] for n in nodes if indegree[n["id"]] == 0)
    order: list[str] = []
    while queue:
        node_id = queue.popleft()
        order.append(node_id)
        for _, edge in outgoing[node_id]:
            indegree[edge["target"]] -= 1
            if indegree[edge["target"]] == 0:
                queue.append(edge["target"])

    outputs: dict[str, dict[str, Any]] = {}
    records: list[dict[str, Any]] = []
    active_edges: set[int] = set()
    executed_nodes: set[str] = set()
    final: Any = None
    for node_id in order:
        node = by_id[node_id]
        kind = node["type"]
        config = node.get("data", {}).get("config", {})
        live_inputs = [(idx, edge) for idx, edge in incoming[node_id] if idx in active_edges]
        if incoming[node_id] and not live_inputs:
            records.append({"node_id": node_id, "node_name": node.get("data", {}).get("label", kind), "status": "skipped", "inputs": {}, "outputs": {}, "logs": ["Skipped because no active branch reached this node."], "duration_ms": 0})
            continue
        executed_nodes.add(node_id)
        node_inputs: dict[str, Any] = {}
        for _, edge in live_inputs:
            source_output = outputs.get(edge["source"], {})
            handle = edge.get("sourceHandle") or "value"
            node_inputs[edge.get("targetHandle") or "input"] = source_output.get(handle)
        logs: list[Any] = [f"Executed {kind} node."]
        metadata: dict[str, Any] = {}
        if kind == "input":
            result = {"value": supplied}
            node_inputs = {"supplied": supplied}
        elif kind == "mock_llm":
            template = config.get("prompt", "Mock response: {{nodes.input.value}}")
            rendered = resolve(template, outputs)
            result = {"text": f"Mock response: {rendered}"}
            node_inputs = {"prompt": rendered}
        elif kind == "llm":
            prompt = resolve(config.get("prompt", ""), outputs, strict=True)
            system_prompt = resolve(config.get("system_prompt", ""), outputs, strict=True)
            if not isinstance(prompt, str) or not prompt.strip():
                raise ValueError(f"LLM node '{node_id}' needs a prompt template.")
            if len(prompt) > MAX_PROMPT_CHARS:
                raise ValueError(f"LLM prompt exceeds the {MAX_PROMPT_CHARS} character test limit.")
            if not isinstance(system_prompt, str) or len(system_prompt) > MAX_SYSTEM_PROMPT_CHARS:
                raise ValueError(f"LLM system instructions exceed the {MAX_SYSTEM_PROMPT_CHARS} character test limit.")
            provider_name = config.get("provider", "gemini")
            model = config.get("model", MAX_GEMINI_MODEL)
            temperature = min(2.0, max(0.0, float(config.get("temperature", 1.0))))
            max_tokens = min(MAX_OUTPUT_TOKENS, max(1, int(config.get("max_output_tokens", 128))))
            timeout = min(120.0, max(1.0, float(config.get("timeout_seconds", 30))))
            if provider_name == "gemini":
                reserve_gemini_call(run_id, model)
            generated = await providers.get(provider_name).generate(
                prompt=prompt, system_prompt=str(system_prompt), model=model,
                temperature=temperature, max_output_tokens=max_tokens, timeout_seconds=timeout,
            )
            result = {"text": generated.text, "provider": generated.provider, "model": generated.model}
            node_inputs = {"prompt": prompt, "system_prompt": system_prompt}
            metadata = {"provider": generated.provider, "model": generated.model, "latency_ms": generated.latency_ms,
                        "input_tokens": generated.input_tokens, "output_tokens": generated.output_tokens}
        elif kind == "python":
            value = node_inputs.get("input", supplied)
            input_path = str(config.get("input_path", ""))
            if input_path:
                for part in input_path.split("."):
                    if isinstance(value, dict):
                        value = value.get(part)
                    elif isinstance(value, list) and part.isdigit() and int(part) < len(value):
                        value = value[int(part)]
                    else:
                        value = None
                        break
            operation = config.get("operation", "uppercase")
            if operation in {"uppercase", "lowercase", "trim", "word_count"}:
                if not isinstance(value, str):
                    raise ValueError(f"Python operation '{operation}' expects text input.")
                result_value = {"uppercase": value.upper(), "lowercase": value.lower(), "trim": value.strip(), "word_count": len(value.split())}[operation]
            elif operation == "length":
                if not isinstance(value, (str, list, dict)):
                    raise ValueError("Python operation 'length' expects text, a list, or an object.")
                result_value = len(value)
            elif operation == "json_get":
                result_value = value
                path = str(config.get("path", ""))
                if not path:
                    raise ValueError("Python operation 'json_get' requires a field path.")
                for part in path.split("."):
                    if isinstance(result_value, dict):
                        result_value = result_value.get(part)
                    elif isinstance(result_value, list) and part.isdigit() and int(part) < len(result_value):
                        result_value = result_value[int(part)]
                    else:
                        result_value = None
                        break
            elif operation == "split":
                if not isinstance(value, str):
                    raise ValueError("Python operation 'split' expects text input.")
                separator = str(config.get("separator", "\\n"))
                if separator == "\\n":
                    separator = "\n"
                result_value = value.split(separator) if separator else value.split()
            elif operation == "sum":
                if not isinstance(value, list) or any(not isinstance(item, (int, float)) or isinstance(item, bool) for item in value):
                    raise ValueError("Python operation 'sum' expects a list of numbers.")
                result_value = sum(value)
            else:  # join
                if not isinstance(value, list) or any(not isinstance(item, (str, int, float, bool)) for item in value):
                    raise ValueError("Python operation 'join' expects a list of simple values.")
                result_value = str(config.get("separator", ", ")).join(str(item) for item in value)
            result = {"value": result_value}
            logs = [f"Executed predefined Python operation '{operation}'. No user code was executed."]
        elif kind == "condition":
            condition_input = node_inputs.get("input", supplied)
            passed = _condition_passes(condition_input, config)
            branch = "true" if passed else "false"
            result = {"value": passed, "branch": branch, "true": condition_input if passed else None, "false": condition_input if not passed else None}
            logs = [f"Condition evaluated to {branch} using '{config.get('operator', 'eq')}'."]
        elif kind == "loop":
            collection_template = config.get("collection", "{{nodes.input.value.items}}")
            collection = resolve(collection_template, outputs) if isinstance(collection_template, str) and collection_template.strip() else node_inputs.get("input")
            if not isinstance(collection, list):
                raise ValueError(f"Loop node '{node_id}' collection must resolve to a list.")
            limit = min(MAX_LOOP_ITERATIONS, int(config.get("max_iterations", 3)))
            selected = collection[:limit]
            item_template = config.get("item_template", "{{item}}")
            values = []
            iterations = []
            for iteration, item in enumerate(selected):
                rendered = resolve(item_template, outputs, {"item": item, "index": iteration})
                values.append(rendered)
                iterations.append({"iteration": iteration + 1, "input": item, "output": rendered})
            stop_reason = "max_iterations" if len(collection) > limit else "collection_exhausted"
            result = {"value": values, "items": values, "iteration_count": len(values), "stop_reason": stop_reason}
            node_inputs = {"collection": collection}
            logs = iterations + [{"stop_reason": stop_reason}]
        else:  # output
            value_template = config.get("value")
            if isinstance(value_template, str) and value_template.strip():
                result = {"value": resolve(value_template, outputs)}
            else:
                result = {"value": node_inputs.get("input")}
            final = result["value"]
        outputs[node_id] = result
        records.append({"node_id": node_id, "node_name": node.get("data", {}).get("label", kind), "status": "succeeded", "inputs": node_inputs, "outputs": result, "logs": logs, "duration_ms": metadata.get("latency_ms", 0), "provider_metadata": metadata or None})
        for edge_index, edge in outgoing[node_id]:
            if kind == "condition" and edge.get("sourceHandle") != result["branch"]:
                continue
            active_edges.add(edge_index)
    return {"value": final}, records


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/node-types")
def node_types() -> dict[str, Any]:
    return {"available": sorted(SUPPORTED), "unavailable": sorted(UNAVAILABLE), "providers": ["mock", *providers.names()]}


@app.get("/api/workflows")
def list_workflows() -> list[dict[str, Any]]:
    with connect() as db:
        rows = db.execute("SELECT * FROM workflows ORDER BY updated_at DESC").fetchall()
    return [{"id": r["id"], "name": r["name"], "description": r["description"], "definition": json.loads(r["definition"]), "created_at": r["created_at"], "updated_at": r["updated_at"]} for r in rows]


@app.post("/api/workflows")
def create_workflow(body: WorkflowBody) -> dict[str, Any]:
    workflow_id, stamp = str(uuid.uuid4()), now()
    with connect() as db:
        db.execute("INSERT INTO workflows VALUES (?, ?, ?, ?, ?, ?)", (workflow_id, body.name, body.description, json.dumps(body.definition), stamp, stamp))
    return {"id": workflow_id, "name": body.name, "description": body.description, "definition": body.definition, "created_at": stamp, "updated_at": stamp}


@app.get("/api/workflows/{workflow_id}")
def get_workflow(workflow_id: str) -> dict[str, Any]:
    with connect() as db:
        row = db.execute("SELECT * FROM workflows WHERE id=?", (workflow_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Workflow not found")
    return {"id": row["id"], "name": row["name"], "description": row["description"], "definition": json.loads(row["definition"]), "created_at": row["created_at"], "updated_at": row["updated_at"]}


@app.patch("/api/workflows/{workflow_id}")
def update_workflow(workflow_id: str, body: WorkflowBody) -> dict[str, Any]:
    stamp = now()
    with connect() as db:
        result = db.execute("UPDATE workflows SET name=?, description=?, definition=?, updated_at=? WHERE id=?", (body.name, body.description, json.dumps(body.definition), stamp, workflow_id))
        if not result.rowcount:
            raise HTTPException(404, "Workflow not found")
    return get_workflow(workflow_id)


@app.delete("/api/workflows/{workflow_id}")
def delete_workflow(workflow_id: str) -> dict[str, bool]:
    with connect() as db:
        result = db.execute("DELETE FROM workflows WHERE id=?", (workflow_id,))
        if not result.rowcount:
            raise HTTPException(404, "Workflow not found")
    return {"deleted": True}


@app.post("/api/workflows/{workflow_id}/duplicate")
def duplicate_workflow(workflow_id: str) -> dict[str, Any]:
    original = get_workflow(workflow_id)
    body = WorkflowBody(name=f"{original['name']} copy", description=original["description"], definition=original["definition"])
    return create_workflow(body)


@app.post("/api/workflows/{workflow_id}/validate")
def validate_workflow(workflow_id: str) -> dict[str, Any]:
    workflow = get_workflow(workflow_id)
    errors = validate_graph(workflow["definition"])
    return {"valid": not errors, "errors": errors}


def gemini_calls_today() -> int:
    today = datetime.now(timezone.utc).date().isoformat()
    with connect() as db:
        return db.execute(
            "SELECT COUNT(*) FROM llm_call_usage WHERE provider='gemini' AND substr(requested_at, 1, 10)=?",
            (today,),
        ).fetchone()[0]


def reserve_gemini_call(run_id: str, model: str) -> None:
    """Atomically reserve one daily test call before sending a billable request."""
    today = datetime.now(timezone.utc).date().isoformat()
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        count = db.execute(
            "SELECT COUNT(*) FROM llm_call_usage WHERE provider='gemini' AND substr(requested_at, 1, 10)=?",
            (today,),
        ).fetchone()[0]
        if count >= MAX_GEMINI_CALLS_PER_UTC_DAY:
            raise HTTPException(429, detail=f"Test limit reached: at most {MAX_GEMINI_CALLS_PER_UTC_DAY} live Gemini calls per UTC day.")
        db.execute(
            "INSERT INTO llm_call_usage VALUES (?, ?, 'gemini', ?, ?)",
            (str(uuid.uuid4()), run_id, model, now()),
        )


@app.post("/api/workflows/{workflow_id}/runs")
async def run_workflow(workflow_id: str, body: RunBody) -> dict[str, Any]:
    workflow = get_workflow(workflow_id)
    graph = workflow["definition"]
    errors = validate_graph(graph)
    if errors:
        raise HTTPException(422, detail={"message": "Workflow validation failed", "errors": errors})
    run_input, input_errors = prepare_run_input(graph, body.input)
    if input_errors:
        raise HTTPException(422, detail={"message": "Workflow input is invalid", "errors": input_errors})
    live_gemini = any(node.get("type") == "llm" and node.get("data", {}).get("config", {}).get("provider", "gemini") == "gemini" for node in normalize_graph(graph).get("nodes", []))
    if live_gemini and gemini_calls_today() >= MAX_GEMINI_CALLS_PER_UTC_DAY:
        raise HTTPException(429, detail=f"Test limit reached: at most {MAX_GEMINI_CALLS_PER_UTC_DAY} live Gemini calls per UTC day.")
    run_id, started = str(uuid.uuid4()), now()
    try:
        result, records = await execute(graph, run_input, run_id)
        if len(json.dumps(result)) > MAX_OUTPUT_BYTES:
            raise ValueError("Run output exceeds the size limit.")
        status, error = "succeeded", None
    except HTTPException:
        raise
    except Exception as exc:
        result, records, status, error = None, [], "failed", {"message": str(exc)}
    completed = now()
    with connect() as db:
        db.execute("INSERT INTO runs VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (run_id, workflow_id, status, json.dumps(run_input), json.dumps(result), json.dumps(error), started, completed))
        for record in records:
            db.execute(
                "INSERT INTO node_executions (id, run_id, node_id, node_name, status, input_json, output_json, error_json, logs, duration_ms, provider_metadata_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (str(uuid.uuid4()), run_id, record["node_id"], record["node_name"], record["status"], json.dumps(record["inputs"]), json.dumps(record["outputs"]), None, json.dumps(record["logs"]), record["duration_ms"], json.dumps(record.get("provider_metadata")) if record.get("provider_metadata") else None),
            )
    return {"id": run_id, "workflow_id": workflow_id, "status": status, "input": run_input, "output": result, "error": error, "started_at": started, "completed_at": completed, "nodes": records}


@app.get("/api/runs/{run_id}")
def get_run(run_id: str) -> dict[str, Any]:
    with connect() as db:
        row = db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        nodes = db.execute("SELECT * FROM node_executions WHERE run_id=? ORDER BY rowid", (run_id,)).fetchall()
    if not row:
        raise HTTPException(404, "Run not found")
    return {"id": row["id"], "workflow_id": row["workflow_id"], "status": row["status"], "input": json.loads(row["input_json"]), "output": json.loads(row["output_json"]) if row["output_json"] else None, "error": json.loads(row["error_json"]) if row["error_json"] else None, "started_at": row["started_at"], "completed_at": row["completed_at"], "nodes": [{"node_id": n["node_id"], "node_name": n["node_name"], "status": n["status"], "inputs": json.loads(n["input_json"]), "outputs": json.loads(n["output_json"]) if n["output_json"] else None, "error": json.loads(n["error_json"]) if n["error_json"] else None, "logs": json.loads(n["logs"]), "duration_ms": n["duration_ms"], "provider_metadata": json.loads(n["provider_metadata_json"]) if n["provider_metadata_json"] else None} for n in nodes]}
