import sqlite3
from fastapi.testclient import TestClient
import pytest
from app.main import app, validate_graph
import time


def run_until_complete(client, workflow_id, payload, headers=None):
    response = client.post(f"/api/workflows/{workflow_id}/runs", json=payload, headers=headers)
    assert response.status_code == 202
    run = response.json()
    for _ in range(300):
        current = client.get(f"/api/runs/{run['id']}", headers=headers).json()
        if current["status"] in {"succeeded", "failed", "cancelled"}:
            return current
        time.sleep(0.01)
    raise AssertionError("Run did not finish in time")


def graph():
    return {"schema_version": "1.0", "nodes": [
        {"id": "input", "type": "input", "position": {"x": 0, "y": 0}, "data": {"label": "Input", "kind": "input", "config": {}}},
        {"id": "llm", "type": "mock_llm", "position": {"x": 200, "y": 0}, "data": {"label": "Mock LLM", "kind": "mock_llm", "config": {"prompt": "Hello {{nodes.input.value.name}}"}}},
        {"id": "output", "type": "output", "position": {"x": 400, "y": 0}, "data": {"label": "Output", "kind": "output", "config": {"value": "{{nodes.llm.text}}"}}}],
        "edges": [{"id": "a", "source": "input", "target": "llm"}, {"id": "b", "source": "llm", "target": "output"}]}


def test_validator_rejects_cycles_and_unavailable_nodes():
    definition = graph()
    definition["edges"].append({"id": "c", "source": "output", "target": "input"})
    assert any("Cycles" in e for e in validate_graph(definition))
    definition = graph()
    definition["nodes"][1]["type"] = "python"
    definition["nodes"][1]["data"]["config"]["operation"] = "exec"
    assert any("unsupported operation" in e for e in validate_graph(definition))


def test_workflow_crud_and_run(monkeypatch, tmp_path):
    monkeypatch.setattr("app.main.DB_PATH", tmp_path / "test.db")
    with TestClient(app) as client:
        created = client.post("/api/workflows", json={"name": "Demo", "description": "", "definition": graph()}).json()
        assert client.get(f"/api/workflows/{created['id']}").status_code == 200
        run = run_until_complete(client, created['id'], {"input": {"name": "Ada"}})
        assert run["status"] == "succeeded"
        assert run["output"]["value"] == "Mock response: Hello Ada"
        history = client.get(f"/api/workflows/{created['id']}/runs")
        assert history.status_code == 200
        assert len(history.json()) == 1
        assert history.json()[0]["id"] == run["id"]
        assert history.json()[0]["input"] == {"name": "Ada"}
        listed = client.get("/api/workflows").json()
        assert listed[0]["last_run_status"] == "succeeded"
        assert listed[0]["last_run_at"] == run["started_at"]
        inspected = client.get(f"/api/runs/{run['id']}").json()
        assert len(inspected["nodes"]) == 3
        assert client.delete(f"/api/workflows/{created['id']}").json()["deleted"]


def test_run_history_can_be_deleted_without_deleting_workflow(monkeypatch, tmp_path):
    monkeypatch.setattr("app.main.DB_PATH", tmp_path / "delete-history.db")
    with TestClient(app) as client:
        created = client.post("/api/workflows", json={"name": "Erase runs", "description": "", "definition": graph()}).json()
        run = run_until_complete(client, created["id"], {"input": {"name": "Private input"}})
        response = client.delete(f"/api/workflows/{created['id']}/runs")
        assert response.status_code == 200
        assert response.json() == {"deleted_runs": 1}
        assert client.get(f"/api/workflows/{created['id']}/runs").json() == []
        assert client.get(f"/api/workflows/{created['id']}").status_code == 200
        assert client.get(f"/api/runs/{run['id']}").status_code == 404
        with sqlite3.connect(tmp_path / "delete-history.db") as db:
            assert db.execute("SELECT COUNT(*) FROM node_executions WHERE run_id=?", (run["id"],)).fetchone()[0] == 0


def test_run_history_paginates_with_stable_order_and_validates_offset(monkeypatch, tmp_path):
    path = tmp_path / "paged-history.db"
    monkeypatch.setattr("app.main.DB_PATH", path)
    with TestClient(app) as client:
        workflow = client.post("/api/workflows", json={"name": "Paged history", "description": "", "definition": graph()}).json()
        with sqlite3.connect(path) as db:
            for run_id in ("run-a", "run-b", "run-c"):
                db.execute("INSERT INTO runs VALUES (?, ?, 'succeeded', '{}', '{}', NULL, '2026-11-27T00:00:00+00:00', '2026-11-27T00:00:01+00:00')", (run_id, workflow["id"]))
        first = client.get(f"/api/workflows/{workflow['id']}/runs?limit=2")
        second = client.get(f"/api/workflows/{workflow['id']}/runs?limit=2&offset=2")
        assert [run["id"] for run in first.json()] == ["run-c", "run-b"]
        assert [run["id"] for run in second.json()] == ["run-a"]
        assert client.get(f"/api/workflows/{workflow['id']}/runs?offset=-1").status_code == 422


def test_local_frontend_cors_preflight():
    with TestClient(app) as client:
        response = client.options(
            "/api/workflows",
            headers={
                "Origin": "http://127.0.0.1:5173",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            },
        )
        assert response.status_code == 200
        assert response.headers["access-control-allow-origin"] == "http://127.0.0.1:5173"


def test_legacy_react_flow_workflow_type_can_run(monkeypatch, tmp_path):
    monkeypatch.setattr("app.main.DB_PATH", tmp_path / "legacy.db")
    legacy = graph()
    for node in legacy["nodes"]:
        node["type"] = "workflow"
    with TestClient(app) as client:
        created = client.post("/api/workflows", json={"name": "Legacy", "description": "", "definition": legacy}).json()
        valid = client.post(f"/api/workflows/{created['id']}/validate").json()
        assert valid["valid"]
        run = run_until_complete(client, created['id'], {"input": {"name": "Ada"}})
        assert run["status"] == "succeeded"
        assert run["output"]["value"] == "Mock response: Hello Ada"


def test_validate_reports_disconnected_nodes_as_non_blocking_warnings(monkeypatch, tmp_path):
    monkeypatch.setattr("app.main.DB_PATH", tmp_path / "unreachable-warning.db")
    definition = graph()
    definition["nodes"].append({
        "id": "orphan", "type": "mock_llm", "position": {"x": 600, "y": 0},
        "data": {"label": "Detached node", "kind": "mock_llm", "config": {"prompt": "unused"}},
    })
    with TestClient(app) as client:
        created = client.post("/api/workflows", json={"name": "Unreachable warning", "description": "", "definition": definition}).json()
        validated = client.post(f"/api/workflows/{created['id']}/validate").json()
    assert validated["valid"] is True
    assert validated["errors"] == []
    assert validated["warnings"] == ["Node 'Detached node' is unreachable from an Input node and will be skipped."]


def test_condition_only_runs_selected_branch(monkeypatch, tmp_path):
    monkeypatch.setattr("app.main.DB_PATH", tmp_path / "branch.db")
    definition = {
        "schema_version": "1.0",
        "nodes": [
            {"id": "input", "type": "input", "position": {"x": 0, "y": 0}, "data": {"label": "Input", "kind": "input", "config": {}}},
            {"id": "condition", "type": "condition", "position": {"x": 150, "y": 0}, "data": {"label": "Condition", "kind": "condition", "config": {"path": "approved", "operator": "eq", "value": True}}},
            {"id": "yes", "type": "output", "position": {"x": 300, "y": -60}, "data": {"label": "Approved", "kind": "output", "config": {"value": "{{nodes.condition.true}}"}}},
            {"id": "no", "type": "output", "position": {"x": 300, "y": 60}, "data": {"label": "Rejected", "kind": "output", "config": {"value": "{{nodes.condition.false}}"}}},
        ],
        "edges": [
            {"id": "a", "source": "input", "sourceHandle": "value", "target": "condition", "targetHandle": "input"},
            {"id": "b", "source": "condition", "sourceHandle": "true", "target": "yes", "targetHandle": "input"},
            {"id": "c", "source": "condition", "sourceHandle": "false", "target": "no", "targetHandle": "input"},
        ],
    }
    with TestClient(app) as client:
        workflow = client.post("/api/workflows", json={"name": "Branch", "description": "", "definition": definition}).json()
        run = run_until_complete(client, workflow['id'], {"input": {"approved": True}})
        false_run = run_until_complete(client, workflow['id'], {"input": {"approved": False}})
    assert run["status"] == "succeeded"
    assert run["output"]["value"] == {"approved": True}
    assert next(n for n in run["nodes"] if n["node_id"] == "yes")["status"] == "succeeded"
    assert next(n for n in run["nodes"] if n["node_id"] == "no")["status"] == "skipped"
    assert false_run["output"]["value"] == {"approved": False}
    assert next(n for n in false_run["nodes"] if n["node_id"] == "yes")["status"] == "skipped"
    assert next(n for n in false_run["nodes"] if n["node_id"] == "no")["status"] == "succeeded"


def test_loop_is_bounded_and_records_iterations(monkeypatch, tmp_path):
    monkeypatch.setattr("app.main.DB_PATH", tmp_path / "loop.db")
    definition = {
        "schema_version": "1.0",
        "nodes": [
            {"id": "input", "type": "input", "position": {"x": 0, "y": 0}, "data": {"label": "Input", "kind": "input", "config": {}}},
            {"id": "loop", "type": "loop", "position": {"x": 150, "y": 0}, "data": {"label": "Loop", "kind": "loop", "config": {"collection": "{{nodes.input.value.items}}", "item_template": "item={{item}} at {{index}}", "max_iterations": 2}}},
            {"id": "output", "type": "output", "position": {"x": 300, "y": 0}, "data": {"label": "Output", "kind": "output", "config": {"value": "{{nodes.loop.value}}"}}},
        ],
        "edges": [
            {"id": "a", "source": "input", "sourceHandle": "value", "target": "loop", "targetHandle": "input"},
            {"id": "b", "source": "loop", "sourceHandle": "value", "target": "output", "targetHandle": "input"},
        ],
    }
    with TestClient(app) as client:
        workflow = client.post("/api/workflows", json={"name": "Bounded loop", "description": "", "definition": definition}).json()
        run = run_until_complete(client, workflow['id'], {"input": {"items": ["a", "b", "c"]}})
    assert run["status"] == "succeeded"
    assert run["output"]["value"] == ["item=a at 0", "item=b at 1"]
    loop_record = next(n for n in run["nodes"] if n["node_id"] == "loop")
    assert loop_record["outputs"]["stop_reason"] == "max_iterations"
    assert [entry["iteration"] for entry in loop_record["logs"] if isinstance(entry, dict) and "iteration" in entry] == [1, 2]


def test_invalid_loop_limit_is_rejected():
    definition = graph()
    loop = {"id": "loop", "type": "loop", "data": {"label": "Loop", "kind": "loop", "config": {"max_iterations": 100}}}
    definition["nodes"].append(loop)
    assert any("max_iterations" in error for error in validate_graph(definition))


def test_gemini_provider_returns_provider_neutral_result(monkeypatch):
    from app.providers.gemini import GeminiProvider
    monkeypatch.setenv("GEMINI_API_KEY", "test-secret")
    monkeypatch.setattr(GeminiProvider, "_request_json", staticmethod(lambda request, timeout: {"output_text": "hello", "usage": {"input_tokens": 3, "output_tokens": 2}}))
    import asyncio
    result = asyncio.run(GeminiProvider().generate(prompt="say hello", system_prompt="", model="test-model", temperature=1, max_output_tokens=100, timeout_seconds=2))
    assert (result.text, result.provider, result.model) == ("hello", "gemini", "test-model")
    assert (result.input_tokens, result.output_tokens) == (3, 2)


def test_llm_provider_metadata_is_persisted(monkeypatch, tmp_path):
    from app.main import providers
    from app.providers.base import ProviderResult

    class FakeProvider:
        name = "fake"

        async def generate(self, **kwargs):
            return ProviderResult("provider answer", "fake", kwargs["model"], 12, 5, 2)

    monkeypatch.setattr("app.main.DB_PATH", tmp_path / "provider-run.db")
    monkeypatch.setitem(providers._providers, "fake", FakeProvider())
    definition = graph()
    definition["nodes"][1]["type"] = "llm"
    definition["nodes"][1]["data"]["kind"] = "llm"
    definition["nodes"][1]["data"]["config"] = {"provider": "fake", "model": "test-model", "prompt": "Hello"}
    definition["nodes"][1]["data"]["label"] = "LLM"
    definition["edges"][1]["sourceHandle"] = "text"
    with TestClient(app) as client:
        workflow = client.post("/api/workflows", json={"name": "Provider", "description": "", "definition": definition}).json()
        run = run_until_complete(client, workflow['id'], {"input": {}})
        inspected = client.get(f"/api/runs/{run['id']}").json()
    llm_record = next(n for n in inspected["nodes"] if n["node_id"] == "llm")
    assert llm_record["provider_metadata"] == {"provider": "fake", "model": "test-model", "latency_ms": 12, "input_tokens": 5, "output_tokens": 2}


def test_provider_exception_details_are_not_persisted(monkeypatch, tmp_path):
    import json
    from app.main import providers

    class LeakyProvider:
        name = "fake"
        async def generate(self, **kwargs):
            raise RuntimeError("request leaked private-provider-token")

    monkeypatch.setattr("app.main.DB_PATH", tmp_path / "provider-error.db")
    monkeypatch.setitem(providers._providers, "fake", LeakyProvider())
    definition = graph()
    definition["nodes"][1]["type"] = "llm"
    definition["nodes"][1]["data"]["kind"] = "llm"
    definition["nodes"][1]["data"]["config"] = {"provider": "fake", "model": "test-model", "prompt": "Hello"}
    definition["nodes"][1]["data"]["label"] = "LLM"
    definition["edges"][1]["sourceHandle"] = "text"
    with TestClient(app) as client:
        workflow = client.post("/api/workflows", json={"name": "Provider error", "description": "", "definition": definition}).json()
        run = run_until_complete(client, workflow["id"], {"input": {}})
    assert run["status"] == "failed"
    assert "private-provider-token" not in json.dumps(run)
    llm_record = next(node for node in run["nodes"] if node["node_id"] == "llm")
    assert llm_record["error"]["message"] == "LLM provider request failed. Check provider configuration and backend logs."


def test_unexpected_run_error_is_logged_without_exception_text(monkeypatch, tmp_path, caplog):
    import json
    secret = "private-unexpected-exception-token"
    monkeypatch.setattr("app.main.DB_PATH", tmp_path / "unexpected-error.db")

    async def fail_unexpectedly(*args, **kwargs):
        raise RuntimeError(secret)

    monkeypatch.setattr("app.main.workflow_executor.execute", fail_unexpectedly)
    with TestClient(app) as client:
        workflow = client.post("/api/workflows", json={"name": "Unexpected error", "description": "", "definition": graph()}).json()
        run = run_until_complete(client, workflow["id"], {"input": {"name": "Ada"}})
    assert run["status"] == "failed"
    assert run["error"]["message"] == "Workflow run failed due to an internal error. Check backend logs."
    assert secret not in json.dumps(run)
    assert secret not in caplog.text
    assert "RuntimeError" in caplog.text


def test_provider_registry_endpoint_is_extensible():
    with TestClient(app) as client:
        response = client.get("/api/node-types").json()
    assert "gemini" in response["providers"]
    assert "llm" in response["available"]
    assert "loop" in response["available"]
    assert "http" in response["available"]
    assert "http" not in response["unavailable"]
    assert "agent" in response["available"]
    assert "agent" not in response["unavailable"]


def test_output_node_passes_through_connected_llm_value(monkeypatch, tmp_path):
    monkeypatch.setattr("app.main.DB_PATH", tmp_path / "passthrough.db")
    definition = graph()
    definition["nodes"][2]["data"]["config"] = {}
    with TestClient(app) as client:
        workflow = client.post("/api/workflows", json={"name": "Pass through", "description": "", "definition": definition}).json()
        run = run_until_complete(client, workflow['id'], {"input": {"name": "Ada"}})
    assert run["output"]["value"] == "Mock response: Hello Ada"


def test_test_mode_rejects_multiple_live_llm_nodes():
    definition = graph()
    for node_id in ("live1", "live2"):
        definition["nodes"].append({"id": node_id, "type": "llm", "position": {"x": 0, "y": 0}, "data": {"kind": "llm", "label": "Gemini", "config": {"provider": "gemini", "model": "gemini-3.8-flash", "prompt": "hi"}}})
    assert any("at most one live LLM" in error for error in validate_graph(definition))


def test_test_mode_rejects_other_gemini_models():
    definition = graph()
    definition["nodes"][1]["type"] = "llm"
    definition["nodes"][1]["data"]["kind"] = "llm"
    definition["nodes"][1]["data"]["config"] = {"provider": "gemini", "model": "gemini-pro", "prompt": "hi"}
    assert any("restricted" in error for error in validate_graph(definition))


def test_daily_gemini_call_cap_is_enforced_before_provider_request(monkeypatch, tmp_path):
    from app.main import now
    import uuid

    monkeypatch.setattr("app.main.DB_PATH", tmp_path / "quota.db")
    definition = graph()
    definition["nodes"][1]["type"] = "llm"
    definition["nodes"][1]["data"]["kind"] = "llm"
    definition["nodes"][1]["data"]["config"] = {"provider": "gemini", "model": "gemini-3.8-flash", "prompt": "hi"}
    with TestClient(app) as client:
        workflow = client.post("/api/workflows", json={"name": "Quota", "description": "", "definition": definition}).json()
        with sqlite3.connect(tmp_path / "quota.db") as db:
            for index in range(10):
                db.execute("INSERT INTO llm_call_usage (id, run_id, provider, model, requested_at, owner_id) VALUES (?, ?, 'gemini', 'gemini-3.8-flash', ?, ?)", (str(uuid.uuid4()), f"run-{index}", now(), f"other-user-{index}"))
        response = client.post(f"/api/workflows/{workflow['id']}/runs", json={"input": {}})
    assert response.status_code == 429
    assert "at most 10" in response.json()["detail"]


def test_input_node_schema_builds_typed_run_input(monkeypatch, tmp_path):
    monkeypatch.setattr("app.main.DB_PATH", tmp_path / "input-schema.db")
    definition = graph()
    definition["nodes"][0]["data"]["config"]["fields"] = [
        {"name": "name", "label": "Name", "type": "string", "required": True},
        {"name": "count", "label": "Count", "type": "number", "required": False, "default": 3},
    ]
    with TestClient(app) as client:
        workflow = client.post("/api/workflows", json={"name": "Typed input", "description": "", "definition": definition}).json()
        run = run_until_complete(client, workflow['id'], {"input": {"name": "Ada"}})
        missing = client.post(f"/api/workflows/{workflow['id']}/runs", json={"input": {}})
        wrong_type = client.post(f"/api/workflows/{workflow['id']}/runs", json={"input": {"name": 12}})
    assert run["input"] == {"name": "Ada", "count": 3}
    assert run["output"]["value"] == "Mock response: Hello Ada"
    assert missing.status_code == 422
    assert "required" in str(missing.json())
    assert wrong_type.status_code == 422
    assert "string" in str(wrong_type.json())


def test_predefined_python_operations_run_without_user_code(monkeypatch, tmp_path):
    monkeypatch.setattr("app.main.DB_PATH", tmp_path / "python-ops.db")
    definition = {
        "schema_version": "1.0",
        "nodes": [
            {"id": "input", "type": "input", "position": {"x": 0, "y": 0}, "data": {"label": "Input", "kind": "input", "config": {"fields": [{"name": "text", "type": "string", "required": True}]}}},
            {"id": "transform", "type": "python", "position": {"x": 150, "y": 0}, "data": {"label": "Transform", "kind": "python", "config": {"operation": "uppercase", "input_path": "text"}}},
            {"id": "output", "type": "output", "position": {"x": 300, "y": 0}, "data": {"label": "Output", "kind": "output", "config": {}}},
        ],
        "edges": [
            {"id": "a", "source": "input", "sourceHandle": "value", "target": "transform", "targetHandle": "input"},
            {"id": "b", "source": "transform", "sourceHandle": "value", "target": "output", "targetHandle": "input"},
        ],
    }
    with TestClient(app) as client:
        workflow = client.post("/api/workflows", json={"name": "Safe transform", "description": "", "definition": definition}).json()
        run = run_until_complete(client, workflow['id'], {"input": {"text": "carnivorous animals"}})
    assert run["status"] == "succeeded"
    assert run["output"]["value"] == "CARNIVOROUS ANIMALS"
    transform = next(node for node in run["nodes"] if node["node_id"] == "transform")
    assert "No user code was executed" in transform["logs"][0]


def test_gemini_text_can_be_split_and_passed_to_loop_without_another_model_call(monkeypatch, tmp_path):
    monkeypatch.setattr("app.main.DB_PATH", tmp_path / "split-loop.db")
    definition = {
        "schema_version": "1.0",
        "nodes": [
            {"id": "input", "type": "input", "position": {"x": 0, "y": 0}, "data": {"label": "Input", "kind": "input", "config": {"fields": []}}},
            {"id": "mock", "type": "mock_llm", "position": {"x": 100, "y": 0}, "data": {"label": "Mock text", "kind": "mock_llm", "config": {"prompt": "alpha\nbeta"}}},
            {"id": "split", "type": "python", "position": {"x": 200, "y": 0}, "data": {"label": "Split", "kind": "python", "config": {"operation": "split", "separator": "\\n"}}},
            {"id": "loop", "type": "loop", "position": {"x": 300, "y": 0}, "data": {"label": "Loop", "kind": "loop", "config": {"collection": "", "max_iterations": 5, "item_template": "{{item}}"}}},
            {"id": "output", "type": "output", "position": {"x": 400, "y": 0}, "data": {"label": "Output", "kind": "output", "config": {}}},
        ],
        "edges": [
            {"id": "a", "source": "input", "sourceHandle": "value", "target": "mock", "targetHandle": "input"},
            {"id": "b", "source": "mock", "sourceHandle": "text", "target": "split", "targetHandle": "input"},
            {"id": "c", "source": "split", "sourceHandle": "value", "target": "loop", "targetHandle": "input"},
            {"id": "d", "source": "loop", "sourceHandle": "value", "target": "output", "targetHandle": "input"},
        ],
    }
    with TestClient(app) as client:
        workflow = client.post("/api/workflows", json={"name": "Split to loop", "description": "", "definition": definition}).json()
        run = run_until_complete(client, workflow['id'], {"input": {}})
    assert run["status"] == "succeeded"
    assert run["output"]["value"] == ["Mock response: alpha", "beta"]


def test_missing_llm_prompt_reference_fails_before_spending_gemini_quota(monkeypatch, tmp_path):
    monkeypatch.setattr("app.main.DB_PATH", tmp_path / "missing-prompt.db")
    definition = graph()
    llm = definition["nodes"][1]
    llm["type"] = "llm"
    llm["data"]["kind"] = "llm"
    llm["data"]["config"] = {"provider": "gemini", "model": "gemini-3.8-flash", "prompt": "Summarize: {{nodes.wrong_id.value.text}}"}
    with TestClient(app) as client:
        workflow = client.post("/api/workflows", json={"name": "Missing prompt input", "description": "", "definition": definition}).json()
        run = run_until_complete(client, workflow['id'], {"input": {"name": "Ada"}})
    assert run["status"] == "failed"
    assert "Check the connected node ID and field name" in run["error"]["message"]
    from app.main import gemini_calls_today
    assert gemini_calls_today() == 0


def test_failed_run_persists_failed_node_inputs_and_error(monkeypatch, tmp_path):
    monkeypatch.setattr("app.main.DB_PATH", tmp_path / "failed-node.db")
    definition = graph()
    definition["nodes"][1]["type"] = "python"
    definition["nodes"][1]["data"]["kind"] = "python"
    definition["nodes"][1]["data"]["config"] = {"operation": "uppercase"}
    definition["nodes"][1]["data"]["label"] = "Uppercase"
    definition["edges"][1]["sourceHandle"] = "value"
    with TestClient(app) as client:
        workflow = client.post("/api/workflows", json={"name": "Failure details", "description": "", "definition": definition}).json()
        run = run_until_complete(client, workflow['id'], {"input": {"name": "Ada"}})
        inspected = client.get(f"/api/runs/{run['id']}").json()
    assert run["status"] == "failed"
    failed = next(node for node in run["nodes"] if node["node_id"] == "llm")
    persisted_failed = next(node for node in inspected["nodes"] if node["node_id"] == "llm")
    assert failed["status"] == "failed"
    assert failed["inputs"]["input"] == {"name": "Ada"}
    assert "expects text input" in failed["error"]["message"]
    assert persisted_failed["error"] == failed["error"]



def test_running_workflow_can_be_cancelled(monkeypatch, tmp_path):
    import asyncio
    import threading
    from app.main import providers

    started = threading.Event()

    class SlowProvider:
        name = "slow"
        calls = 0

        async def generate(self, **kwargs):
            self.calls += 1
            started.set()
            await asyncio.sleep(30)
            return ProviderResult("late response", "slow", kwargs["model"])

    monkeypatch.setattr("app.main.DB_PATH", tmp_path / "cancel.db")
    slow_provider = SlowProvider()
    monkeypatch.setitem(providers._providers, "slow", slow_provider)
    definition = graph()
    definition["nodes"][1]["type"] = "llm"
    definition["nodes"][1]["data"]["kind"] = "llm"
    definition["nodes"][1]["data"]["config"] = {"provider": "slow", "model": "slow-test", "prompt": "Hello"}
    with TestClient(app) as client:
        workflow = client.post("/api/workflows", json={"name": "Cancel me", "description": "", "definition": definition}).json()
        response = client.post(f"/api/workflows/{workflow['id']}/runs", json={"input": {"name": "Ada"}})
        assert response.status_code == 202
        run = response.json()
        assert run["status"] in {"queued", "running"}
        assert started.wait(timeout=2)
        cancelling = client.post(f"/api/runs/{run['id']}/cancel")
        assert cancelling.status_code == 200
        for _ in range(100):
            run = client.get(f"/api/runs/{run['id']}").json()
            if run["status"] == "interrupted":
                break
            time.sleep(0.01)
        inspected = client.get(f"/api/runs/{run['id']}").json()
    assert inspected["status"] == "interrupted"
    assert any(node["status"] == "interrupted" for node in inspected["nodes"])
    assert "side effects may have completed" in inspected["error"]["message"]
    with sqlite3.connect(tmp_path / "cancel.db") as db:
        assert db.execute("SELECT COUNT(*) FROM run_jobs WHERE run_id=?", (run["id"],)).fetchone()[0] == 1
    with TestClient(app) as restarted_client:
        reopened = restarted_client.get(f"/api/runs/{run['id']}").json()
    assert reopened["status"] == "interrupted"
    assert slow_provider.calls == 1


def test_cancellation_at_clean_node_boundary_remains_cancelled(monkeypatch, tmp_path):
    import asyncio
    import threading
    path = tmp_path / "cancel-boundary.db"
    monkeypatch.setattr("app.main.DB_PATH", path)
    started = threading.Event()

    async def wait_before_starting_node(*args, **kwargs):
        started.set()
        await asyncio.sleep(30)

    monkeypatch.setattr("app.main.workflow_executor.execute", wait_before_starting_node)
    with TestClient(app) as client:
        workflow = client.post("/api/workflows", json={"name": "Boundary cancel", "description": "", "definition": graph()}).json()
        created = client.post(f"/api/workflows/{workflow['id']}/runs", json={"input": {"name": "Ada"}}).json()
        assert started.wait(timeout=2)
        assert client.post(f"/api/runs/{created['id']}/cancel").status_code == 200
        for _ in range(100):
            run = client.get(f"/api/runs/{created['id']}").json()
            if run["status"] == "cancelled":
                break
            time.sleep(0.01)
        assert run["status"] == "cancelled"
        assert run["nodes"] == []
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM run_jobs WHERE run_id=?", (created["id"],)).fetchone()[0] == 0


def test_health_checks_database(monkeypatch, tmp_path):
    monkeypatch.setattr("app.main.DB_PATH", tmp_path / "health.db")
    with TestClient(app) as client:
        response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_api_rejects_request_bodies_above_configured_limit(monkeypatch, tmp_path):
    from app.workflow.constants import MAX_REQUEST_BODY_BYTES
    monkeypatch.setattr("app.main.DB_PATH", tmp_path / "oversized-request.db")
    with TestClient(app) as client:
        response = client.post("/api/workflows", content=b"x" * (MAX_REQUEST_BODY_BYTES + 1), headers={"Content-Type": "application/json"})
    assert response.status_code == 413
    assert "1000000-byte limit" in response.json()["detail"]


def test_api_body_limit_also_counts_chunked_request_bytes():
    import asyncio
    from app.main import RequestBodyLimitMiddleware
    response_messages = []
    requests = iter([
        {"type": "http.request", "body": b"123", "more_body": True},
        {"type": "http.request", "body": b"456", "more_body": False},
    ])

    async def receive():
        return next(requests)

    async def send(message):
        response_messages.append(message)

    async def consume_body(_scope, inner_receive, inner_send):
        while (await inner_receive()).get("more_body"):
            pass
        await inner_send({"type": "http.response.start", "status": 200, "headers": []})

    scope = {"type": "http", "method": "POST", "path": "/api/workflows", "headers": []}
    middleware = RequestBodyLimitMiddleware(consume_body, max_bytes=5)
    asyncio.run(middleware(scope, receive, send))
    assert response_messages[0]["status"] == 413
    assert b"5-byte limit" in response_messages[1]["body"]


def test_health_hides_database_error_details(monkeypatch):
    import sqlite3

    with TestClient(app) as client:
        def unavailable_database():
            raise sqlite3.OperationalError("secret path /private/customer-data.db")

        monkeypatch.setattr("app.main.connect", unavailable_database)
        response = client.get("/api/health")
    assert response.status_code == 503
    assert response.json() == {"detail": "Database unavailable."}
    assert "customer-data" not in response.text


def test_startup_rejects_non_loopback_bind_without_invite_authentication(monkeypatch):
    monkeypatch.setenv("WORKFLOW_HOST", "0.0.0.0")
    monkeypatch.delenv("WORKFLOW_INVITE_TOKENS", raising=False)
    with pytest.raises(RuntimeError, match="non-loopback.*WORKFLOW_INVITE_TOKENS"):
        with TestClient(app):
            pass


def test_startup_allows_non_loopback_bind_with_invite_authentication(monkeypatch, tmp_path):
    import json

    token = "z" * 40
    monkeypatch.setenv("WORKFLOW_HOST", "0.0.0.0")
    monkeypatch.setenv("WORKFLOW_INVITE_TOKENS", json.dumps({"beta-user": token}))
    monkeypatch.setattr("app.main.DB_PATH", tmp_path / "remote-bind.db")
    with TestClient(app) as client:
        assert client.get("/api/session").status_code == 401
        response = client.get("/api/session", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200
    assert response.json() == {"user_id": "beta-user", "invite_only": True}


def test_remote_startup_rejects_http_secrets_without_a_host_allowlist(monkeypatch, tmp_path):
    import json

    monkeypatch.setenv("WORKFLOW_HOST", "0.0.0.0")
    monkeypatch.setenv("WORKFLOW_INVITE_TOKENS", json.dumps({"beta-user": "z" * 40}))
    monkeypatch.setenv("HTTP_SECRET_VALUES", json.dumps({"beta-user": {"API_TOKEN": "test-only-secret"}}))
    monkeypatch.delenv("HTTP_ALLOWED_HOSTS", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.setattr("app.main.DB_PATH", tmp_path / "remote-http-secret-no-allowlist.db")

    with pytest.raises(RuntimeError, match="HTTP_SECRET_VALUES requires HTTP_ALLOWED_HOSTS"):
        with TestClient(app):
            pass


def test_remote_startup_allows_http_secrets_with_an_exact_host_allowlist(monkeypatch, tmp_path):
    import json

    monkeypatch.setenv("WORKFLOW_HOST", "0.0.0.0")
    monkeypatch.setenv("WORKFLOW_INVITE_TOKENS", json.dumps({"beta-user": "z" * 40}))
    monkeypatch.setenv("HTTP_SECRET_VALUES", json.dumps({"beta-user": {"API_TOKEN": "test-only-secret"}}))
    monkeypatch.setenv("HTTP_ALLOWED_HOSTS", "api.example.com,service.example.net")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.setattr("app.main.DB_PATH", tmp_path / "remote-http-secret-allowlist.db")

    with TestClient(app) as client:
        assert client.get("/api/health").status_code == 200


def test_loopback_http_secrets_do_not_require_a_host_allowlist(monkeypatch, tmp_path):
    import json

    monkeypatch.setenv("WORKFLOW_HOST", "127.0.0.1")
    monkeypatch.setenv("HTTP_SECRET_VALUES", json.dumps({"local": {"API_TOKEN": "test-only-secret"}}))
    monkeypatch.delenv("HTTP_ALLOWED_HOSTS", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.setattr("app.main.DB_PATH", tmp_path / "local-http-secret-no-allowlist.db")

    with TestClient(app) as client:
        assert client.get("/api/health").status_code == 200


def test_remote_startup_rejects_live_gemini_without_a_positive_cost_budget(monkeypatch, tmp_path):
    import json

    monkeypatch.setenv("WORKFLOW_HOST", "0.0.0.0")
    monkeypatch.setenv("WORKFLOW_INVITE_TOKENS", json.dumps({"beta-user": "z" * 40}))
    monkeypatch.setenv("GEMINI_API_KEY", "test-only-key")
    for name in (
        "GEMINI_COST_INPUT_USD_PER_MILLION_TOKENS",
        "GEMINI_COST_OUTPUT_USD_PER_MILLION_TOKENS",
        "GEMINI_DAILY_BUDGET_USD",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("app.main.DB_PATH", tmp_path / "remote-gemini-no-budget.db")

    with pytest.raises(RuntimeError, match="Non-loopback Gemini access requires positive"):
        with TestClient(app):
            pass


def test_remote_startup_allows_live_gemini_with_positive_cost_budget(monkeypatch, tmp_path):
    import json

    monkeypatch.setenv("WORKFLOW_HOST", "0.0.0.0")
    monkeypatch.setenv("WORKFLOW_INVITE_TOKENS", json.dumps({"beta-user": "z" * 40}))
    monkeypatch.setenv("GEMINI_API_KEY", "test-only-key")
    monkeypatch.setenv("GEMINI_COST_INPUT_USD_PER_MILLION_TOKENS", "1")
    monkeypatch.setenv("GEMINI_COST_OUTPUT_USD_PER_MILLION_TOKENS", "2")
    monkeypatch.setenv("GEMINI_DAILY_BUDGET_USD", "0.25")
    monkeypatch.setattr("app.main.DB_PATH", tmp_path / "remote-gemini-budget.db")

    with TestClient(app) as client:
        assert client.get("/api/health").status_code == 200
        assert client.get("/api/session", headers={"Authorization": "Bearer " + "z" * 40}).status_code == 200


def test_loopback_development_does_not_require_cost_budget_for_configured_key(monkeypatch, tmp_path):
    monkeypatch.setenv("WORKFLOW_HOST", "127.0.0.1")
    monkeypatch.setenv("GEMINI_API_KEY", "test-only-key")
    for name in (
        "GEMINI_COST_INPUT_USD_PER_MILLION_TOKENS",
        "GEMINI_COST_OUTPUT_USD_PER_MILLION_TOKENS",
        "GEMINI_DAILY_BUDGET_USD",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("app.main.DB_PATH", tmp_path / "local-gemini-no-budget.db")

    with TestClient(app) as client:
        assert client.get("/api/health").status_code == 200


def test_loopback_bind_security_recognizes_ipv4_ipv6_and_localhost(monkeypatch):
    from app.main import validate_bind_security

    monkeypatch.delenv("WORKFLOW_INVITE_TOKENS", raising=False)
    for host in ("127.0.0.1", "localhost", "::1", "[::1]"):
        validate_bind_security(host=host, invite_tokens={})


def test_invite_authentication_scopes_workflows_and_runs(monkeypatch, tmp_path):
    import json

    alice = "a" * 40
    bob = "b" * 40
    monkeypatch.setenv("WORKFLOW_INVITE_TOKENS", json.dumps({"alice": alice, "bob": bob}))
    monkeypatch.setattr("app.main.DB_PATH", tmp_path / "owners.db")
    with TestClient(app) as client:
        assert client.get("/api/session").status_code == 401
        alice_headers = {"Authorization": f"Bearer {alice}"}
        bob_headers = {"Authorization": f"Bearer {bob}"}
        created = client.post("/api/workflows", headers=alice_headers, json={"name": "Alice", "description": "", "definition": graph()})
        assert created.status_code == 200
        workflow_id = created.json()["id"]
        run = client.post(f"/api/workflows/{workflow_id}/runs", headers=alice_headers, json={"input": {"name": "Ada"}})
        assert run.status_code == 202
        run_id = run.json()["id"]
        for _ in range(300):
            run = client.get(f"/api/runs/{run_id}", headers=alice_headers)
            if run.json()["status"] in {"succeeded", "failed", "cancelled"}:
                break
            time.sleep(0.01)
        assert run.json()["status"] == "succeeded"

        assert client.get("/api/session", headers=bob_headers).json() == {"user_id": "bob", "invite_only": True}
        assert client.get("/api/workflows", headers=bob_headers).json() == []
        assert client.get(f"/api/workflows/{workflow_id}", headers=bob_headers).status_code == 404
        assert client.patch(f"/api/workflows/{workflow_id}", headers=bob_headers, json={"name": "Stolen", "description": "", "definition": graph()}).status_code == 404
        assert client.delete(f"/api/workflows/{workflow_id}", headers=bob_headers).status_code == 404
        assert client.post(f"/api/workflows/{workflow_id}/duplicate", headers=bob_headers).status_code == 404
        assert client.post(f"/api/workflows/{workflow_id}/validate", headers=bob_headers).status_code == 404
        assert client.get(f"/api/workflows/{workflow_id}/runs", headers=bob_headers).status_code == 404
        assert client.get(f"/api/runs/{run_id}", headers=bob_headers).status_code == 404
        assert client.post(f"/api/runs/{run_id}/cancel", headers=bob_headers).status_code == 404
        assert client.get(f"/api/workflows/{workflow_id}", headers=alice_headers).status_code == 200


def test_non_ascii_invite_token_is_rejected_with_401(monkeypatch):
    import json
    from fastapi import HTTPException
    from app.auth import authenticate

    monkeypatch.setenv("WORKFLOW_INVITE_TOKENS", json.dumps({"alice": "a" * 40}))
    with pytest.raises(HTTPException) as error:
        authenticate("Bearer " + "é" * 40)
    assert error.value.status_code == 401


def test_invite_configuration_rejects_short_tokens(monkeypatch):
    import json
    from app.auth import load_invite_tokens

    monkeypatch.setenv("WORKFLOW_INVITE_TOKENS", json.dumps({"alice": "short"}))
    with pytest.raises(RuntimeError, match="at least 32 ASCII"):
        load_invite_tokens()


def test_workflow_owner_migration_preserves_local_data(monkeypatch, tmp_path):
    import sqlite3
    from app.main import init_db

    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE workflows (id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', definition TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)")
        db.execute("INSERT INTO workflows VALUES ('existing', 'Local', '', '{}', 'now', 'now')")
        db.execute("CREATE TABLE runs (id TEXT PRIMARY KEY, workflow_id TEXT NOT NULL, status TEXT NOT NULL, input_json TEXT NOT NULL, output_json TEXT, error_json TEXT, started_at TEXT NOT NULL, completed_at TEXT)")
        db.execute("INSERT INTO runs VALUES ('old-run', 'existing', 'succeeded', '{}', '{}', NULL, 'now', 'now')")
        db.execute("CREATE TABLE llm_call_usage (id TEXT PRIMARY KEY, run_id TEXT NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL, requested_at TEXT NOT NULL)")
        db.execute("INSERT INTO llm_call_usage VALUES ('old-call', 'old-run', 'gemini', 'test-model', '2026-11-28T00:00:00+00:00')")
    monkeypatch.setattr("app.main.DB_PATH", path)
    init_db()
    with sqlite3.connect(path) as db:
        owner = db.execute("SELECT owner_id FROM workflows WHERE id='existing'").fetchone()[0]
        usage_columns = {row[1] for row in db.execute("PRAGMA table_info(llm_call_usage)")}
        migrated_usage = db.execute("SELECT owner_id, input_tokens, output_tokens, usage_reported FROM llm_call_usage WHERE id='old-call'").fetchone()
    assert owner == "local"
    assert {"owner_id", "input_tokens", "output_tokens", "usage_reported"} <= usage_columns
    assert migrated_usage == ("local", None, None, 0)


def test_active_run_limit_is_per_user_and_enforced_atomically(monkeypatch, tmp_path):
    import json
    import sqlite3
    from datetime import datetime, timezone
    from app.workflow.constants import MAX_ACTIVE_RUNS_PER_USER

    alice = "a" * 40
    bob = "b" * 40
    monkeypatch.setenv("WORKFLOW_INVITE_TOKENS", json.dumps({"alice": alice, "bob": bob}))
    path = tmp_path / "active-limit.db"
    monkeypatch.setattr("app.main.DB_PATH", path)
    with TestClient(app) as client:
        alice_headers = {"Authorization": f"Bearer {alice}"}
        bob_headers = {"Authorization": f"Bearer {bob}"}
        workflow = client.post("/api/workflows", headers=alice_headers, json={"name": "Alice", "description": "", "definition": graph()}).json()
        started = datetime.now(timezone.utc).isoformat()
        with sqlite3.connect(path) as db:
            for index in range(MAX_ACTIVE_RUNS_PER_USER):
                db.execute("INSERT INTO runs VALUES (?, ?, 'queued', '{}', NULL, NULL, ?, NULL)", (f"active-{index}", workflow["id"], started))
        response = client.post(f"/api/workflows/{workflow['id']}/runs", headers=alice_headers, json={"input": {"name": "Ada"}})
        assert response.status_code == 429
        assert "active per user" in response.json()["detail"]

        other = client.post("/api/workflows", headers=bob_headers, json={"name": "Bob", "description": "", "definition": graph()}).json()
        accepted = client.post(f"/api/workflows/{other['id']}/runs", headers=bob_headers, json={"input": {"name": "Grace"}})
        assert accepted.status_code == 202
        assert run_until_complete(client, other["id"], {"input": {"name": "Grace"}}, bob_headers)["status"] == "succeeded"


def test_daily_run_limit_is_per_user(monkeypatch, tmp_path):
    import json
    import sqlite3
    from datetime import datetime, timezone
    from app.workflow.constants import MAX_RUNS_PER_USER_PER_UTC_DAY

    alice = "a" * 40
    bob = "b" * 40
    monkeypatch.setenv("WORKFLOW_INVITE_TOKENS", json.dumps({"alice": alice, "bob": bob}))
    path = tmp_path / "daily-limit.db"
    monkeypatch.setattr("app.main.DB_PATH", path)
    with TestClient(app) as client:
        alice_headers = {"Authorization": f"Bearer {alice}"}
        workflow = client.post("/api/workflows", headers=alice_headers, json={"name": "Alice", "description": "", "definition": graph()}).json()
        started = datetime.now(timezone.utc).isoformat()
        with sqlite3.connect(path) as db:
            for index in range(MAX_RUNS_PER_USER_PER_UTC_DAY):
                db.execute("INSERT INTO runs VALUES (?, ?, 'succeeded', '{}', NULL, NULL, ?, ?)", (f"daily-{index}", workflow["id"], started, started))
        rejected = client.post(f"/api/workflows/{workflow['id']}/runs", headers=alice_headers, json={"input": {"name": "Ada"}})
        assert rejected.status_code == 429
        assert "Daily run limit" in rejected.json()["detail"]

        bob_headers = {"Authorization": f"Bearer {bob}"}
        other = client.post("/api/workflows", headers=bob_headers, json={"name": "Bob", "description": "", "definition": graph()}).json()
        accepted = client.post(f"/api/workflows/{other['id']}/runs", headers=bob_headers, json={"input": {"name": "Grace"}})
        assert accepted.status_code == 202
        assert run_until_complete(client, other["id"], {"input": {"name": "Grace"}}, bob_headers)["status"] == "succeeded"


def test_run_timeout_is_persisted_as_safe_failure(monkeypatch, tmp_path):
    import asyncio
    monkeypatch.setattr("app.main.DB_PATH", tmp_path / "timeout.db")
    monkeypatch.setattr("app.main.MAX_RUN_SECONDS", 0.01)

    async def slow_execution(*args, **kwargs):
        await asyncio.sleep(1)
        return {"value": "too late"}, []

    monkeypatch.setattr("app.main.workflow_executor.execute", slow_execution)
    with TestClient(app) as client:
        workflow = client.post("/api/workflows", json={"name": "Slow", "description": "", "definition": graph()}).json()
        run = run_until_complete(client, workflow["id"], {"input": {"name": "Ada"}})
    assert run["status"] == "failed"
    assert run["error"]["message"] == "Workflow exceeded the 0.01-second execution limit."


def test_run_timeout_during_live_node_marks_side_effect_uncertain(monkeypatch, tmp_path):
    import asyncio
    import threading
    from app.main import providers
    from app.providers.base import ProviderResult
    monkeypatch.setattr("app.main.DB_PATH", tmp_path / "timeout-side-effect.db")
    monkeypatch.setattr("app.main.MAX_RUN_SECONDS", 0.05)
    started = threading.Event()

    class SlowProvider:
        name = "slow-timeout"

        async def generate(self, **kwargs):
            started.set()
            await asyncio.sleep(30)
            return ProviderResult("late response", "slow-timeout", kwargs["model"])

    monkeypatch.setitem(providers._providers, "slow-timeout", SlowProvider())
    definition = graph()
    definition["nodes"][1]["type"] = "llm"
    definition["nodes"][1]["data"]["kind"] = "llm"
    definition["nodes"][1]["data"]["config"] = {"provider": "slow-timeout", "model": "slow-test", "prompt": "Hello"}
    with TestClient(app) as client:
        workflow = client.post("/api/workflows", json={"name": "Timeout side effect", "description": "", "definition": definition}).json()
        created = client.post(f"/api/workflows/{workflow['id']}/runs", json={"input": {"name": "Ada"}}).json()
        assert started.wait(timeout=2)
        for _ in range(100):
            run = client.get(f"/api/runs/{created['id']}").json()
            if run["status"] in {"interrupted", "failed"}:
                break
            time.sleep(0.01)
        assert run["status"] == "interrupted"
        assert any(node["status"] == "interrupted" for node in run["nodes"])
        assert "side effects may have completed" in run["error"]["message"]


def test_startup_marks_legacy_runs_without_recovery_snapshots_interrupted(monkeypatch, tmp_path):
    import sqlite3
    path = tmp_path / "restart-legacy.db"
    monkeypatch.setattr("app.main.DB_PATH", path)
    with TestClient(app):
        pass
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO workflows (id, name, description, definition, created_at, updated_at, owner_id) VALUES ('restart-workflow', 'Restart', '', '{}', 'now', 'now', 'local')")
        for run_id, status in (("queued-run", "queued"), ("running-run", "running"), ("waiting-run", "waiting"), ("canceling-run", "cancelling")):
            db.execute("INSERT INTO runs VALUES (?, 'restart-workflow', ?, '{}', NULL, NULL, '2026-01-01T00:00:00+00:00', NULL)", (run_id, status))
        db.execute("INSERT INTO runs VALUES ('queued-with-active-node', 'restart-workflow', 'queued', '{}', NULL, NULL, '2026-01-01T00:00:00+00:00', NULL)")
        for run_id, node_status in (("running-run", "running"), ("queued-with-active-node", "running")):
            db.execute(
                "INSERT INTO node_executions (id, run_id, node_id, node_name, status, input_json, output_json, error_json, logs, duration_ms) VALUES (?, ?, 'side-effect', 'Side effect', ?, '{}', NULL, NULL, '[]', 1)",
                (f"node-{run_id}", run_id, node_status),
            )
    with TestClient(app) as client:
        for run_id in ("queued-run", "running-run", "waiting-run", "canceling-run", "queued-with-active-node"):
            run = client.get(f"/api/runs/{run_id}").json()
            if run_id == "queued-run":
                assert run["status"] == "failed"
                assert "no safe recoverable job snapshot" in run["error"]["message"]
            elif run_id in {"running-run", "queued-with-active-node"}:
                assert run["status"] == "interrupted"
                assert run["nodes"][0]["status"] == "interrupted"
                assert "side effects are uncertain" in run["error"]["message"]
            elif run_id == "canceling-run":
                assert run["status"] == "interrupted"
            else:
                assert run["status"] == "interrupted"
                assert "manual intervention" in run["error"]["message"]


def test_restart_resumes_at_last_completed_node_and_preserves_prior_records(monkeypatch, tmp_path):
    import json
    import sqlite3
    path = tmp_path / "node-boundary-recovery.db"
    monkeypatch.setattr("app.main.DB_PATH", path)
    definition = graph()
    with TestClient(app) as client:
        workflow = client.post("/api/workflows", json={"name": "Recover boundary", "description": "", "definition": definition}).json()
    edited = graph()
    edited["nodes"][1]["data"]["config"]["prompt"] = "Changed prompt: {{nodes.input.value.name}}"
    run_id, started = "boundary-recovery-run", "2026-11-27T00:00:00+00:00"
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO runs VALUES (?, ?, 'running', ?, NULL, NULL, ?, NULL)", (run_id, workflow["id"], json.dumps({"name": "Ada"}), started))
        db.execute("INSERT INTO run_jobs VALUES (?, 'local', ?, ?)", (run_id, json.dumps(definition), started))
        db.execute("UPDATE workflows SET definition=? WHERE id=?", (json.dumps(edited), workflow["id"]))
        db.execute(
            "INSERT INTO node_executions (id, run_id, node_id, node_name, status, input_json, output_json, error_json, logs, duration_ms, provider_metadata_json) VALUES (?, ?, 'input', 'Input', 'succeeded', ?, ?, NULL, ?, 1, NULL)",
            ("saved-input", run_id, json.dumps({"supplied": {"name": "Ada"}}), json.dumps({"value": {"name": "Ada"}}), json.dumps(["Input finished before restart."])),
        )
    with TestClient(app) as client:
        for _ in range(300):
            run = client.get(f"/api/runs/{run_id}").json()
            if run["status"] in {"succeeded", "failed", "cancelled", "interrupted"}:
                break
            time.sleep(0.01)
        assert run["status"] == "succeeded"
        assert run["output"]["value"] == "Mock response: Hello Ada"
        assert run["nodes"][0]["logs"] == ["Input finished before restart."]
        assert sum(node["node_id"] == "input" for node in run["nodes"]) == 1


def test_restart_marks_inflight_side_effect_node_interrupted_without_retry(monkeypatch, tmp_path):
    import json
    import sqlite3
    path = tmp_path / "node-interruption.db"
    monkeypatch.setattr("app.main.DB_PATH", path)
    async def must_not_replay(*args, **kwargs):
        raise AssertionError("An in-flight side effect must not be replayed after restart.")
    monkeypatch.setattr("app.main.workflow_executor.execute", must_not_replay)
    definition = graph()
    with TestClient(app) as client:
        workflow = client.post("/api/workflows", json={"name": "No retry", "description": "", "definition": definition}).json()
    run_id, started = "interrupted-run", "2026-11-27T00:00:00+00:00"
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO runs VALUES (?, ?, 'running', ?, NULL, NULL, ?, NULL)", (run_id, workflow["id"], json.dumps({"name": "Ada"}), started))
        db.execute("INSERT INTO run_jobs VALUES (?, 'local', ?, ?)", (run_id, json.dumps(definition), started))
        db.execute("INSERT INTO node_executions VALUES (?, ?, 'input', 'Input', 'succeeded', ?, ?, NULL, ?, 1, NULL)", ("saved-input", run_id, json.dumps({}), json.dumps({"value": {"name": "Ada"}}), json.dumps(["completed"])))
        db.execute("INSERT INTO node_executions VALUES (?, ?, 'llm', 'External action', 'running', ?, '{}', NULL, ?, 0, NULL)", ("active-node", run_id, json.dumps({"prompt": "uncertain"}), json.dumps(["Node execution started."])))
    with TestClient(app) as client:
        run = client.get(f"/api/runs/{run_id}").json()
    assert run["status"] == "interrupted"
    assert run["nodes"][0]["status"] == "succeeded"
    assert run["nodes"][1]["status"] == "interrupted"
    assert "not retried" in run["nodes"][1]["error"]["message"]


def test_restart_marks_waiting_run_with_snapshot_for_manual_intervention(monkeypatch, tmp_path):
    import json
    import sqlite3
    path = tmp_path / "waiting-recovery.db"
    monkeypatch.setattr("app.main.DB_PATH", path)
    definition = graph()
    with TestClient(app) as client:
        workflow = client.post("/api/workflows", json={"name": "Waiting run", "description": "", "definition": definition}).json()
    run_id, started = "waiting-recovery-run", "2026-11-27T00:00:00+00:00"
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO runs VALUES (?, ?, 'waiting', '{}', NULL, NULL, ?, NULL)", (run_id, workflow["id"], started))
        db.execute("INSERT INTO run_jobs VALUES (?, 'local', ?, ?)", (run_id, json.dumps(definition), started))
    with TestClient(app) as client:
        run = client.get(f"/api/runs/{run_id}").json()
    assert run["status"] == "interrupted"
    assert "Waiting runs are not supported" in run["error"]["message"]


@pytest.mark.parametrize(("node_status", "expected_status"), [("running", "interrupted"), ("cancelled", "interrupted"), (None, "cancelled")])
def test_restart_handles_stale_cancellation_without_losing_uncertain_node_state(monkeypatch, tmp_path, node_status, expected_status):
    import json
    import sqlite3
    path = tmp_path / f"stale-cancel-{node_status or 'boundary'}.db"
    monkeypatch.setattr("app.main.DB_PATH", path)
    async def must_not_replay(*args, **kwargs):
        raise AssertionError("A stale cancellation must never dispatch the run again.")
    monkeypatch.setattr("app.main.workflow_executor.execute", must_not_replay)
    definition = graph()
    with TestClient(app) as client:
        workflow = client.post("/api/workflows", json={"name": "Stale cancellation", "description": "", "definition": definition}).json()
    run_id, started = "stale-cancel-run", "2026-11-27T00:00:00+00:00"
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO runs VALUES (?, ?, 'cancelling', '{}', NULL, NULL, ?, NULL)", (run_id, workflow["id"], started))
        db.execute("INSERT INTO run_jobs VALUES (?, 'local', ?, ?)", (run_id, json.dumps(definition), started))
        if node_status:
            db.execute("INSERT INTO node_executions VALUES (?, ?, 'http', 'External HTTP', ?, '{}', '{}', NULL, ?, 0, NULL)", ("uncertain-node", run_id, node_status, json.dumps(["Node execution started."])))
    with TestClient(app) as client:
        run = client.get(f"/api/runs/{run_id}").json()
    assert run["status"] == expected_status
    if node_status:
        assert run["nodes"][0]["status"] == "interrupted"
        assert "side effects" in run["nodes"][0]["error"]["message"]
    with sqlite3.connect(path) as db:
        snapshot_count = db.execute("SELECT COUNT(*) FROM run_jobs WHERE run_id=?", (run_id,)).fetchone()[0]
    assert snapshot_count == (1 if expected_status == "interrupted" else 0)


def test_restart_marks_cancelled_node_in_active_run_interrupted(monkeypatch, tmp_path):
    import json
    import sqlite3
    path = tmp_path / "cancelled-node-active-run.db"
    monkeypatch.setattr("app.main.DB_PATH", path)
    async def must_not_replay(*args, **kwargs):
        raise AssertionError("A cancelled in-flight external operation must never be replayed.")
    monkeypatch.setattr("app.main.workflow_executor.execute", must_not_replay)
    definition = graph()
    with TestClient(app) as client:
        workflow = client.post("/api/workflows", json={"name": "Crash before finalization", "description": "", "definition": definition}).json()
    run_id, started = "cancelled-node-active-run", "2026-11-27T00:00:00+00:00"
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO runs VALUES (?, ?, 'running', '{}', NULL, NULL, ?, NULL)", (run_id, workflow["id"], started))
        db.execute("INSERT INTO run_jobs VALUES (?, 'local', ?, ?)", (run_id, json.dumps(definition), started))
        db.execute(
            "INSERT INTO node_executions VALUES (?, ?, 'http', 'External HTTP', 'cancelled', '{}', '{}', NULL, ?, 0, NULL)",
            ("cancelled-node", run_id, json.dumps(["Node execution started."])),
        )
    with TestClient(app) as client:
        run = client.get(f"/api/runs/{run_id}").json()
    assert run["status"] == "interrupted"
    assert run["nodes"][0]["status"] == "interrupted"
    assert "side effects are uncertain" in run["nodes"][0]["error"]["message"]
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM run_jobs WHERE run_id=?", (run_id,)).fetchone()[0] == 1


def test_active_worker_lease_prevents_false_interruption_and_expired_lease_recovers(monkeypatch, tmp_path):
    import json
    import sqlite3
    from datetime import datetime, timedelta, timezone
    path = tmp_path / "lease-expiration.db"
    monkeypatch.setattr("app.main.DB_PATH", path)
    definition = graph()
    with TestClient(app) as client:
        workflow = client.post("/api/workflows", json={"name": "Lease", "description": "", "definition": definition}).json()
    run_id, started = "leased-run", "2026-11-27T00:00:00+00:00"
    lease_until = (datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat()
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO runs VALUES (?, ?, 'queued', ?, NULL, NULL, ?, NULL)", (run_id, workflow["id"], json.dumps({"name": "Ada"}), started))
        db.execute("INSERT INTO run_jobs VALUES (?, 'local', ?, ?)", (run_id, json.dumps(definition), started))
        db.execute("INSERT INTO run_worker_leases VALUES (?, 'other-live-worker', ?, ?)", (run_id, started, lease_until))
    with TestClient(app) as client:
        assert client.get(f"/api/runs/{run_id}").json()["status"] == "queued"
    with sqlite3.connect(path) as db:
        db.execute("UPDATE run_worker_leases SET lease_until='2000-01-01T00:00:00+00:00' WHERE run_id=?", (run_id,))
    with TestClient(app) as client:
        for _ in range(300):
            run = client.get(f"/api/runs/{run_id}").json()
            if run["status"] in {"succeeded", "failed", "cancelled", "interrupted"}:
                break
            time.sleep(0.01)
        assert run["status"] == "succeeded"


def test_graceful_shutdown_waits_for_active_run(monkeypatch, tmp_path):
    import asyncio
    path = tmp_path / "graceful-shutdown.db"
    monkeypatch.setattr("app.main.DB_PATH", path)
    async def slow_but_safe(*args, **kwargs):
        await asyncio.sleep(0.05)
        return {"value": "finished before shutdown"}, []
    monkeypatch.setattr("app.main.workflow_executor.execute", slow_but_safe)
    with TestClient(app) as client:
        workflow = client.post("/api/workflows", json={"name": "Graceful", "description": "", "definition": graph()}).json()
        response = client.post(f"/api/workflows/{workflow['id']}/runs", json={"input": {"name": "Ada"}})
        assert response.status_code == 202
    with TestClient(app) as client:
        run = client.get(f"/api/runs/{response.json()['id']}").json()
    assert run["status"] == "succeeded"
    assert run["output"]["value"] == "finished before shutdown"


def test_http_node_safely_sends_per_user_secret_and_redacts_response(monkeypatch, tmp_path):
    import json
    from app.main import workflow_executor

    secret = "private-api-token-for-alice"
    alice_token = "a" * 40
    monkeypatch.setenv("WORKFLOW_INVITE_TOKENS", json.dumps({"alice": alice_token}))
    monkeypatch.setenv("HTTP_SECRET_VALUES", json.dumps({"alice": {"API_TOKEN": secret}, "bob": {}}))
    monkeypatch.setattr("app.main.DB_PATH", tmp_path / "http.db")
    http_node = workflow_executor.registry.get("http")
    requests = []

    def fake_request(method, url, headers, body, timeout):
        requests.append((method, url, headers, body, timeout))
        return 200, "application/json", json.dumps({"echo": secret, "ok": True}).encode()

    monkeypatch.setattr(http_node, "requester", fake_request)
    definition = {
        "schema_version": "1.0",
        "nodes": [
            {"id": "input", "type": "input", "data": {"kind": "input", "label": "Input", "config": {}}},
            {"id": "http", "type": "http", "data": {"kind": "http", "label": "HTTP", "config": {"method": "POST", "url": "https://api.example.com/v1?campaign=demo", "headers": {"Authorization": "{{secrets.API_TOKEN}}"}, "query": {"page": 2}, "body": {"message": "hello"}}}},
            {"id": "output", "type": "output", "data": {"kind": "output", "label": "Output", "config": {}}},
        ],
        "edges": [
            {"id": "a", "source": "input", "sourceHandle": "value", "target": "http", "targetHandle": "input"},
            {"id": "b", "source": "http", "sourceHandle": "value", "target": "output", "targetHandle": "input"},
        ],
    }
    alice_headers = {"Authorization": f"Bearer {alice_token}"}
    with TestClient(app) as client:
        created = client.post("/api/workflows", headers=alice_headers, json={"name": "HTTP", "description": "", "definition": definition}).json()
        run = run_until_complete(client, created["id"], {"input": {"message": "hello"}}, alice_headers)
    assert run["status"] == "succeeded"
    http_record = next(node for node in run["nodes"] if node["node_id"] == "http")
    assert http_record["outputs"]["body"] == {"echo": "[REDACTED]", "ok": True}
    assert http_record["inputs"]["headers"] == {"Authorization": "[REDACTED]"}
    assert secret not in json.dumps(run)
    assert requests[0][0] == "POST"
    assert requests[0][1].endswith("&page=2")
    assert requests[0][2]["Authorization"] == secret
    assert requests[0][3] == b'{"message":"hello"}'


def test_http_node_rejects_secret_headers_over_plain_http(monkeypatch):
    import asyncio
    import json
    from app.workflow.context import ExecutionContext
    from app.workflow.http_node import HTTPNode

    secret = "test-only-http-secret"
    monkeypatch.setenv("HTTP_SECRET_VALUES", json.dumps({"alice": {"API_TOKEN": secret}}))
    calls = []
    node = HTTPNode(requester=lambda *args: calls.append(args) or (200, "text/plain", b"unexpected"))
    config = {
        "method": "GET",
        "url": "{{nodes.input.value.url}}",
        "headers": {"Authorization": "{{secrets.API_TOKEN}}"},
    }
    context = ExecutionContext(
        "run", {}, outputs={"input": {"value": {"url": "http://api.example.com/private"}}}, user_id="alice",
    )
    with pytest.raises(ValueError, match="require an HTTPS URL"):
        asyncio.run(node.execute({}, config, context))
    assert calls == []


def test_http_graph_validation_rejects_secret_headers_over_plain_http():
    definition = {
        "nodes": [
            {"id": "input", "type": "input", "data": {"kind": "input", "label": "Input", "config": {}}},
            {"id": "http", "type": "http", "data": {"kind": "http", "label": "HTTP", "config": {
                "method": "GET", "url": "http://api.example.com/private",
                "headers": {"Authorization": "{{secrets.API_TOKEN}}"},
            }}},
            {"id": "output", "type": "output", "data": {"kind": "output", "label": "Output", "config": {}}},
        ],
        "edges": [],
    }
    assert any("backend secret references require an HTTPS URL" in error for error in validate_graph(definition))


def test_http_secrets_are_scoped_to_authenticated_user(monkeypatch):
    import json
    from app.workflow.context import ExecutionContext
    from app.workflow.http_node import HTTPNode

    monkeypatch.setenv("HTTP_SECRET_VALUES", json.dumps({"alice": {"API_TOKEN": "alice-only-secret"}}))
    node = HTTPNode(requester=lambda *args: (200, "text/plain", b"ok"))
    config = {"method": "GET", "url": "https://api.example.com", "headers": {"Authorization": "{{secrets.API_TOKEN}}"}}
    with pytest.raises(ValueError, match="not configured for this user"):
        import asyncio
        asyncio.run(node.execute({}, config, ExecutionContext("run", {}, user_id="bob")))


def test_http_ssrf_rejects_private_literals_and_mixed_dns_answers(monkeypatch):
    import socket
    from app.workflow.http_client import resolve_public_destination

    for url in ("http://127.0.0.1/", "http://169.254.169.254/latest/meta-data", "http://[::1]/"):
        with pytest.raises(ValueError, match="public IP"):
            resolve_public_destination(url)

    def mixed_resolution(host, port, type):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("8.8.8.8", port)),
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("10.0.0.8", port)),
        ]

    monkeypatch.setattr("app.workflow.http_client.socket.getaddrinfo", mixed_resolution)
    with pytest.raises(ValueError, match="public IP"):
        resolve_public_destination("https://rebind.example/")


def test_http_url_rejects_signed_url_credential_query_parameters():
    from app.workflow.http_client import validate_http_url_syntax

    for key in ("signature", "X-Amz-Signature", "sig", "oauth_sig", "jwt"):
        with pytest.raises(ValueError, match="Credentials and tokens"):
            validate_http_url_syntax(f"https://api.example.com/resource?{key}=sensitive-value")


def test_http_config_rejects_raw_credentials_and_reserved_headers():
    http = {"id": "http", "type": "http", "data": {"kind": "http", "label": "HTTP", "config": {"method": "GET", "url": "https://api.example.com", "headers": {"Authorization": "Bearer do-not-store"}}}}
    definition = {"nodes": [
        {"id": "input", "type": "input", "data": {"kind": "input", "label": "Input", "config": {}}},
        http,
        {"id": "output", "type": "output", "data": {"kind": "output", "label": "Output", "config": {}}},
    ], "edges": []}
    errors = validate_graph(definition)
    assert any("header 'Authorization'" in error and "secret reference" in error for error in errors)
    http["data"]["config"]["headers"] = {"Host": "127.0.0.1"}
    errors = validate_graph(definition)
    assert any("reserved header" in error for error in errors)


def test_http_response_size_is_limited(monkeypatch):
    from app.workflow.context import ExecutionContext
    from app.workflow.http_client import MAX_HTTP_RESPONSE_BYTES
    from app.workflow.http_node import HTTPNode
    import asyncio

    node = HTTPNode(requester=lambda *args: (200, "text/plain", b"x" * (MAX_HTTP_RESPONSE_BYTES + 1)))
    with pytest.raises(ValueError, match="64 KB limit"):
        asyncio.run(node.execute({}, {"method": "GET", "url": "https://api.example.com"}, ExecutionContext("run", {})))


def test_http_connection_uses_the_vetted_ip_and_never_follows_redirects(monkeypatch):
    import socket
    from app.workflow.http_client import perform_http_request

    monkeypatch.setattr("app.workflow.http_client.socket.getaddrinfo", lambda host, port, type: [
        (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("8.8.8.8", port)),
    ])
    connections = []

    class Response:
        status = 302
        def read(self, limit):
            return b"redirect"
        def getheader(self, name, default=""):
            return "text/plain"

    class PinnedConnection:
        def __init__(self, host, port, destination_ip, timeout):
            connections.append({"host": host, "port": port, "ip": destination_ip, "requests": 0})
        def request(self, method, path, body=None, headers=None):
            connections[-1]["requests"] += 1
        def getresponse(self):
            return Response()
        def close(self):
            pass

    monkeypatch.setattr("app.workflow.http_client._PinnedHTTPSConnection", PinnedConnection)
    result = perform_http_request("GET", "https://public.example/path", {}, None, 3)
    assert result == (302, "text/plain", b"redirect")
    assert connections == [{"host": "public.example", "port": 443, "ip": "8.8.8.8", "requests": 1}]


def test_http_host_allowlist_requires_an_exact_match(monkeypatch):
    import socket
    from app.workflow.http_client import resolve_public_destination

    monkeypatch.setenv("HTTP_ALLOWED_HOSTS", "api.example.com")
    monkeypatch.setattr("app.workflow.http_client.socket.getaddrinfo", lambda host, port, type: [
        (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("8.8.8.8", port)),
    ])
    assert resolve_public_destination("https://api.example.com/")[1] == "8.8.8.8"
    with pytest.raises(ValueError, match="host allowlist"):
        resolve_public_destination("https://sub.api.example.com/")


def test_agent_workflow_persists_tool_trace_and_reserves_each_call(monkeypatch, tmp_path):
    from app.providers.base import ProviderResult

    class FakeAgentProvider:
        name = "gemini"
        def __init__(self):
            self.actions = [
                '{"type":"tool_call","tool":"calculator","arguments":{"expression":"6*7"}}',
                '{"type":"final","answer":"42"}',
            ]
        async def generate(self, **kwargs):
            return ProviderResult(self.actions.pop(0), "gemini", kwargs["model"], 5, 4, 2)

    fake = FakeAgentProvider()
    monkeypatch.setattr("app.workflow.agent_node.providers.get", lambda name: fake)
    monkeypatch.setattr("app.main.DB_PATH", tmp_path / "agent-api.db")
    monkeypatch.setenv("GEMINI_COST_INPUT_USD_PER_MILLION_TOKENS", "2")
    monkeypatch.setenv("GEMINI_COST_OUTPUT_USD_PER_MILLION_TOKENS", "8")
    monkeypatch.setenv("GEMINI_DAILY_BUDGET_USD", "0.01")
    definition = {
        "schema_version": "1.0",
        "nodes": [
            {"id": "input", "type": "input", "position": {"x": 0, "y": 0}, "data": {"label": "Input", "kind": "input", "config": {}}},
            {"id": "agent", "type": "agent", "position": {"x": 180, "y": 0}, "data": {"label": "Agent", "kind": "agent", "config": {"task": "{{nodes.input.value.text}}", "tools": ["calculator"], "max_steps": 2}}},
            {"id": "output", "type": "output", "position": {"x": 360, "y": 0}, "data": {"label": "Output", "kind": "output", "config": {"value": "{{nodes.agent.answer}}"}}},
        ],
        "edges": [
            {"id": "a", "source": "input", "sourceHandle": "value", "target": "agent", "targetHandle": "input"},
            {"id": "b", "source": "agent", "sourceHandle": "answer", "target": "output", "targetHandle": "input"},
        ],
    }
    with TestClient(app) as client:
        workflow = client.post("/api/workflows", json={"name": "Bounded agent", "description": "", "definition": definition}).json()
        run = run_until_complete(client, workflow["id"], {"input": {"text": "calculate"}})
        inspected = client.get(f"/api/runs/{run['id']}").json()
        with sqlite3.connect(tmp_path / "agent-api.db") as db:
            reserved_calls = db.execute("SELECT COUNT(*) FROM llm_call_usage WHERE run_id=?", (run["id"],)).fetchone()[0]
        usage = client.get("/api/usage").json()
    agent_record = next(node for node in inspected["nodes"] if node["node_id"] == "agent")
    assert run["status"] == "succeeded"
    assert run["output"]["value"] == "42"
    assert agent_record["outputs"]["tool_calls"][0]["result"] == {"value": 42}
    assert agent_record["provider_metadata"]["agent_steps"] == 2
    assert reserved_calls == 2
    assert usage["user_attempts"] == 2
    assert usage["user_reported_calls"] == 2
    assert usage["tokenized_calls"] == 2
    assert usage["input_tokens"] == 8
    assert usage["output_tokens"] == 4
    assert usage["cost_estimate"] == pytest.approx(0.000048)
    assert usage["global_cost_estimate"] == pytest.approx(0.000048)
    assert usage["daily_budget_usd"] == pytest.approx(0.01)
    assert usage["daily_budget_remaining_usd"] == pytest.approx(0.009952)


def test_usage_endpoint_scopes_tokens_to_authenticated_owner(monkeypatch, tmp_path):
    import json
    from datetime import datetime, timezone
    path = tmp_path / "usage-owner.db"
    monkeypatch.setattr("app.main.DB_PATH", path)
    alice_token, bob_token = "a" * 40, "b" * 40
    monkeypatch.setenv("WORKFLOW_INVITE_TOKENS", json.dumps({"alice": alice_token, "bob": bob_token}))
    today = datetime.now(timezone.utc).isoformat()
    with TestClient(app) as client:
        with sqlite3.connect(path) as db:
            db.executemany(
                "INSERT INTO llm_call_usage (id, run_id, provider, model, requested_at, owner_id, input_tokens, output_tokens, usage_reported) VALUES (?, ?, 'gemini', 'test-model', ?, ?, ?, ?, 1)",
                [("alice-call", "alice-run", today, "alice", 11, 5), ("bob-call", "bob-run", today, "bob", 101, 50)],
            )
        alice = client.get("/api/usage", headers={"Authorization": f"Bearer {alice_token}"})
        bob = client.get("/api/usage", headers={"Authorization": f"Bearer {bob_token}"})
    assert alice.status_code == bob.status_code == 200
    assert (alice.json()["user_attempts"], alice.json()["input_tokens"], alice.json()["output_tokens"]) == (1, 11, 5)
    assert (bob.json()["user_attempts"], bob.json()["input_tokens"], bob.json()["output_tokens"]) == (1, 101, 50)
    assert alice.json()["tokenized_calls"] == bob.json()["tokenized_calls"] == 1
    assert alice.json()["global_attempts"] == bob.json()["global_attempts"] == 2
    assert alice.json()["user_daily_call_limit"] == bob.json()["user_daily_call_limit"] == 5
    assert alice.json()["user_calls_remaining"] == bob.json()["user_calls_remaining"] == 4


def test_gemini_user_quota_isolated_and_global_quota_remains(monkeypatch, tmp_path):
    from app.main import now, reserve_gemini_call
    from fastapi import HTTPException
    monkeypatch.setattr("app.main.DB_PATH", tmp_path / "user-quota.db")
    with TestClient(app):
        with sqlite3.connect(tmp_path / "user-quota.db") as db:
            for owner in ("alice", "bob"):
                for index in range(5):
                    run_id = f"{owner}-run-{index}"
                    db.execute("INSERT INTO run_jobs VALUES (?, ?, '{}', ?)", (run_id, owner, now()))
        for index in range(5):
            reserve_gemini_call(f"alice-run-{index}", "gemini-3.8-flash")
        with pytest.raises(HTTPException, match="Your test limit is 5"):
            reserve_gemini_call("alice-run-0", "gemini-3.8-flash")
        for index in range(5):
            reserve_gemini_call(f"bob-run-{index}", "gemini-3.8-flash")
        with pytest.raises(HTTPException, match="at most 10"):
            reserve_gemini_call("bob-run-0", "gemini-3.8-flash")


def test_gemini_user_quota_is_atomic_under_concurrent_reservations(monkeypatch, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from fastapi import HTTPException
    from app.main import now, reserve_gemini_call
    path = tmp_path / "concurrent-user-quota.db"
    monkeypatch.setattr("app.main.DB_PATH", path)
    with TestClient(app):
        with sqlite3.connect(path) as db:
            db.executemany("INSERT INTO run_jobs VALUES (?, 'alice', '{}', ?)", [(f"alice-race-{index}", now()) for index in range(12)])

        def reserve(index):
            try:
                reserve_gemini_call(f"alice-race-{index}", "gemini-3.8-flash")
                return True
            except HTTPException as error:
                assert error.status_code == 429
                return False

        with ThreadPoolExecutor(max_workers=12) as executor:
            results = list(executor.map(reserve, range(12)))
        with sqlite3.connect(path) as db:
            reservations = db.execute("SELECT COUNT(*) FROM llm_call_usage WHERE owner_id='alice'").fetchone()[0]
        assert sum(results) == reservations == 5


def test_feedback_is_bounded_owner_scoped_and_user_deletable(monkeypatch, tmp_path):
    import json
    path = tmp_path / "feedback.db"
    monkeypatch.setattr("app.main.DB_PATH", path)
    alice_token, bob_token = "c" * 40, "d" * 40
    monkeypatch.setenv("WORKFLOW_INVITE_TOKENS", json.dumps({"alice": alice_token, "bob": bob_token}))
    alice_headers = {"Authorization": f"Bearer {alice_token}"}
    bob_headers = {"Authorization": f"Bearer {bob_token}"}
    with TestClient(app) as client:
        too_short = client.post("/api/feedback", headers=alice_headers, json={"category": "bug", "message": "short"})
        blank = client.post("/api/feedback", headers=alice_headers, json={"category": "bug", "message": "           "})
        too_long = client.post("/api/feedback", headers=alice_headers, json={"category": "bug", "message": "x" * 4001})
        invalid_category = client.post("/api/feedback", headers=alice_headers, json={"category": "secret", "message": "This is a sufficiently long message."})
        submitted = client.post("/api/feedback", headers=alice_headers, json={"category": "bug", "message": "Canvas loses its saved position after reload."})
        feedback_id = submitted.json()["id"]
        assert too_short.status_code == 422
        assert blank.status_code == too_long.status_code == invalid_category.status_code == 422
        assert submitted.status_code == 201
        assert client.get("/api/feedback", headers=alice_headers).json()[0]["message"] == "Canvas loses its saved position after reload."
        assert client.get("/api/feedback", headers=bob_headers).json() == []
        assert client.delete(f"/api/feedback/{feedback_id}", headers=bob_headers).status_code == 404
        assert client.delete(f"/api/feedback/{feedback_id}", headers=alice_headers).json() == {"deleted": True}
        assert client.get("/api/feedback", headers=alice_headers).json() == []
        for index in range(20):
            response = client.post("/api/feedback", headers=alice_headers, json={"category": "idea", "message": f"Feedback suggestion number {index}."})
            assert response.status_code == 201
        limited = client.post("/api/feedback", headers=alice_headers, json={"category": "idea", "message": "Another suggestion after the limit."})
        assert limited.status_code == 429


def test_startup_resumes_only_persisted_queued_job_snapshot(monkeypatch, tmp_path):
    import json
    import sqlite3
    path = tmp_path / "queued-recovery.db"
    monkeypatch.setattr("app.main.DB_PATH", path)
    definition = graph()
    with TestClient(app) as client:
        workflow = client.post("/api/workflows", json={"name": "Recover queued", "description": "", "definition": definition}).json()
    run_id = "queued-recovery-run"
    started = "2026-11-27T00:00:00+00:00"
    edited_definition = graph()
    edited_definition["nodes"][1]["data"]["config"]["prompt"] = "Changed workflow: {{nodes.input.value.name}}"
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO runs VALUES (?, ?, 'queued', ?, NULL, NULL, ?, NULL)", (run_id, workflow["id"], json.dumps({"name": "Ada"}), started))
        db.execute("INSERT INTO run_jobs VALUES (?, 'local', ?, ?)", (run_id, json.dumps(definition), started))
        db.execute("UPDATE workflows SET definition=? WHERE id=?", (json.dumps(edited_definition), workflow["id"]))
    with TestClient(app) as client:
        for _ in range(300):
            run = client.get(f"/api/runs/{run_id}").json()
            if run["status"] in {"succeeded", "failed", "cancelled"}:
                break
            time.sleep(0.01)
        assert run["status"] == "succeeded"
        assert run["output"]["value"] == "Mock response: Hello Ada"
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM run_jobs WHERE run_id=?", (run_id,)).fetchone()[0] == 0


def test_workflow_deletion_refuses_while_run_is_active(monkeypatch, tmp_path):
    import sqlite3
    path = tmp_path / "active-delete.db"
    monkeypatch.setattr("app.main.DB_PATH", path)
    with TestClient(app) as client:
        workflow = client.post("/api/workflows", json={"name": "Active", "description": "", "definition": graph()}).json()
        with sqlite3.connect(path) as db:
            db.execute("INSERT INTO runs VALUES ('active-delete-run', ?, 'queued', '{}', NULL, NULL, '2026-11-27T00:00:00+00:00', NULL)", (workflow["id"],))
        response = client.delete(f"/api/workflows/{workflow['id']}")
        assert response.status_code == 409
        assert client.get(f"/api/workflows/{workflow['id']}").status_code == 200


def test_allowed_origins_are_exact_deduplicated_and_trimmed():
    from app.main import allowed_origins
    assert allowed_origins(" https://beta.example/,http://localhost:5173,https://beta.example/ ") == ["https://beta.example", "http://localhost:5173"]


def test_shutdown_deadline_marks_active_run_interrupted(monkeypatch, tmp_path):
    import asyncio
    import sqlite3
    path = tmp_path / "shutdown-deadline.db"
    monkeypatch.setattr("app.main.DB_PATH", path)
    monkeypatch.setattr("app.main.WORKER_SHUTDOWN_GRACE_SECONDS", 0.01)
    calls = []
    async def too_slow(*args, **kwargs):
        calls.append("started")
        if len(calls) > 1:
            assert kwargs["resume_records"][0]["status"] == "succeeded"
            assert kwargs["resume_records"][0]["outputs"] == {"value": {"name": "Ada"}}
        await args[3]({
            "node_id": "input", "node_name": "Input", "status": "succeeded",
            "inputs": {"supplied": {"name": "Ada"}}, "outputs": {"value": {"name": "Ada"}},
            "logs": ["Node execution completed."], "duration_ms": 1,
        })
        if len(calls) == 1:
            await asyncio.sleep(1)
        return {"value": "late"}, []
    monkeypatch.setattr("app.main.workflow_executor.execute", too_slow)
    with TestClient(app) as client:
        workflow = client.post("/api/workflows", json={"name": "Shutdown deadline", "description": "", "definition": graph()}).json()
        started = client.post(f"/api/workflows/{workflow['id']}/runs", json={"input": {"name": "Ada"}})
        assert started.status_code == 202
    run_id = started.json()["id"]
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT status, completed_at FROM runs WHERE id=?", (run_id,)).fetchone() == ("queued", None)
        assert db.execute("SELECT COUNT(*) FROM run_jobs WHERE run_id=?", (run_id,)).fetchone()[0] == 1
        assert db.execute("SELECT status, output_json FROM node_executions WHERE run_id=? AND node_id='input'", (run_id,)).fetchone() == (
            "succeeded", '{"value": {"name": "Ada"}}',
        )
    with TestClient(app) as client:
        run = client.get(f"/api/runs/{run_id}").json()
    assert run["status"] == "succeeded"
    assert run["output"]["value"] == "late"
    assert calls == ["started", "started"]


def test_shutdown_deadline_interrupts_persisted_inflight_node(monkeypatch, tmp_path):
    import asyncio
    import sqlite3
    import threading

    path = tmp_path / "shutdown-inflight.db"
    monkeypatch.setattr("app.main.DB_PATH", path)
    monkeypatch.setattr("app.main.WORKER_SHUTDOWN_GRACE_SECONDS", 0.01)
    started = threading.Event()
    calls = []

    async def side_effect_in_flight(*args, **kwargs):
        calls.append("started")
        await args[3]({
            "node_id": "external", "node_name": "External call", "status": "running",
            "inputs": {}, "outputs": {}, "logs": ["Node execution started."], "duration_ms": 0,
        })
        started.set()
        await asyncio.sleep(1)
        return {"value": "late"}, []

    monkeypatch.setattr("app.main.workflow_executor.execute", side_effect_in_flight)
    with TestClient(app) as client:
        workflow = client.post("/api/workflows", json={"name": "Shutdown in flight", "description": "", "definition": graph()}).json()
        response = client.post(f"/api/workflows/{workflow['id']}/runs", json={"input": {"name": "Ada"}})
        assert response.status_code == 202
        run_id = response.json()["id"]
        assert started.wait(timeout=2)

    with sqlite3.connect(path) as db:
        run_status = db.execute("SELECT status FROM runs WHERE id=?", (run_id,)).fetchone()[0]
        node_status = db.execute("SELECT status FROM node_executions WHERE run_id=? AND node_id='external'", (run_id,)).fetchone()[0]
        assert db.execute("SELECT COUNT(*) FROM run_jobs WHERE run_id=?", (run_id,)).fetchone()[0] == 1
    assert run_status == "interrupted"
    assert node_status == "interrupted"
    assert calls == ["started"]


def test_workflow_versions_are_immutable_and_runs_keep_their_version(monkeypatch, tmp_path):
    monkeypatch.setattr("app.main.DB_PATH", tmp_path / "workflow-versions.db")
    with TestClient(app) as client:
        created = client.post("/api/workflows", json={"name": "Versioned", "description": "", "definition": graph()}).json()
        workflow_id = created["id"]
        assert created["current_version_number"] == 1
        first = client.get(f"/api/workflows/{workflow_id}/versions/{created['current_version_id']}").json()
        assert first["definition"] == graph()

        version_two_graph = graph()
        version_two_graph["nodes"][1]["data"]["config"]["prompt"] = "Version two: {{nodes.input.value.name}}"
        updated = client.patch(f"/api/workflows/{workflow_id}", json={"name": "Versioned", "description": "", "definition": version_two_graph}).json()
        assert updated["current_version_number"] == 2
        # Name and description changes alone do not create a graph version.
        metadata_only = client.patch(f"/api/workflows/{workflow_id}", json={"name": "Renamed", "description": "Metadata", "definition": version_two_graph}).json()
        assert metadata_only["current_version_number"] == 2

        run = run_until_complete(client, workflow_id, {"input": {"name": "Ada"}})
        assert run["workflow_version_number"] == 2
        assert run["workflow_version_id"] == updated["current_version_id"]
        version_three_graph = graph()
        version_three_graph["nodes"][1]["data"]["config"]["prompt"] = "Version three: {{nodes.input.value.name}}"
        client.patch(f"/api/workflows/{workflow_id}", json={"name": "Renamed", "description": "", "definition": version_three_graph})

        history = client.get(f"/api/workflows/{workflow_id}/runs").json()
        assert history[0]["workflow_version_number"] == 2
        assert history[0]["workflow_version_id"] == run["workflow_version_id"]
        assert client.get(f"/api/workflows/{workflow_id}/versions/{run['workflow_version_id']}").json()["definition"] == version_two_graph
        assert [item["version_number"] for item in client.get(f"/api/workflows/{workflow_id}/versions").json()] == [3, 2, 1]


def test_workflow_version_endpoints_are_owner_scoped(monkeypatch, tmp_path):
    import json
    alice, bob = "a" * 40, "b" * 40
    monkeypatch.setenv("WORKFLOW_INVITE_TOKENS", json.dumps({"alice": alice, "bob": bob}))
    monkeypatch.setattr("app.main.DB_PATH", tmp_path / "workflow-version-ownership.db")
    with TestClient(app) as client:
        created = client.post("/api/workflows", headers={"Authorization": f"Bearer {alice}"}, json={"name": "Private", "description": "", "definition": graph()}).json()
        bob_headers = {"Authorization": f"Bearer {bob}"}
        assert client.get(f"/api/workflows/{created['id']}/versions", headers=bob_headers).status_code == 404
        assert client.get(f"/api/workflows/{created['id']}/versions/{created['current_version_id']}", headers=bob_headers).status_code == 404


def test_api_rate_limit_is_transactional_and_scoped_per_user(monkeypatch, tmp_path):
    import json
    alice, bob = "a" * 40, "b" * 40
    monkeypatch.setenv("WORKFLOW_INVITE_TOKENS", json.dumps({"alice": alice, "bob": bob}))
    monkeypatch.setattr("app.main.DB_PATH", tmp_path / "api-rate-limit.db")
    monkeypatch.setattr("app.main.MAX_API_REQUESTS_PER_MINUTE", 2)
    with TestClient(app) as client:
        alice_headers = {"Authorization": f"Bearer {alice}"}
        bob_headers = {"Authorization": f"Bearer {bob}"}
        assert client.get("/api/workflows", headers=alice_headers).status_code == 200
        assert client.get("/api/usage", headers=alice_headers).status_code == 200
        limited = client.get("/api/feedback", headers=alice_headers)
        assert limited.status_code == 429
        assert limited.headers.get("retry-after")
        assert "at most 2 API requests per minute" in limited.json()["detail"]
        # One invitee reaching its quota does not consume another user's budget.
        assert client.get("/api/workflows", headers=bob_headers).status_code == 200
        assert client.get("/api/usage", headers=bob_headers).status_code == 200
        assert client.get("/api/health").status_code == 200


def test_api_rate_limit_cannot_be_oversubscribed_concurrently(monkeypatch, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from fastapi import HTTPException
    from app.main import _reserve_api_request
    monkeypatch.setattr("app.main.DB_PATH", tmp_path / "api-rate-concurrency.db")
    monkeypatch.setattr("app.main.MAX_API_REQUESTS_PER_MINUTE", 5)
    with TestClient(app):
        pass

    def reserve():
        try:
            _reserve_api_request("one-owner")
            return True
        except HTTPException as exc:
            assert exc.status_code == 429
            return False

    with ThreadPoolExecutor(max_workers=12) as executor:
        accepted = list(executor.map(lambda _index: reserve(), range(12)))
    assert sum(accepted) == 5


def test_gemini_cost_budget_reserves_upper_bound_then_reconciles_actual_usage(monkeypatch, tmp_path):
    from app.main import now, record_provider_usage, reserve_gemini_call
    from fastapi import HTTPException
    path = tmp_path / "gemini-cost-budget.db"
    monkeypatch.setattr("app.main.DB_PATH", path)
    monkeypatch.setenv("GEMINI_COST_INPUT_USD_PER_MILLION_TOKENS", "2")
    monkeypatch.setenv("GEMINI_COST_OUTPUT_USD_PER_MILLION_TOKENS", "8")
    monkeypatch.setenv("GEMINI_DAILY_BUDGET_USD", "0.0015")
    with TestClient(app) as client:
        with sqlite3.connect(path) as db:
            db.execute("INSERT INTO run_jobs VALUES ('budget-run', 'local', '{}', ?)", (now(),))
        reserve_gemini_call("budget-run", "gemini-3.8-flash", max_input_tokens=100, max_output_tokens=100)
        with pytest.raises(HTTPException, match="daily cost budget"):
            reserve_gemini_call("budget-run", "gemini-3.8-flash", max_input_tokens=100, max_output_tokens=100)
        record_provider_usage("budget-run", 10, 20)
        reserve_gemini_call("budget-run", "gemini-3.8-flash", max_input_tokens=100, max_output_tokens=100)
        usage = client.get("/api/usage").json()
    assert usage["global_attempts"] == 2
    assert usage["cost_estimate"] == pytest.approx(0.00118)
    assert usage["daily_budget_remaining_usd"] == pytest.approx(0.00032)


def test_gemini_budget_requires_both_rates(monkeypatch, tmp_path):
    monkeypatch.setattr("app.main.DB_PATH", tmp_path / "missing-gemini-rates.db")
    monkeypatch.setenv("GEMINI_DAILY_BUDGET_USD", "0.25")
    monkeypatch.delenv("GEMINI_COST_INPUT_USD_PER_MILLION_TOKENS", raising=False)
    monkeypatch.delenv("GEMINI_COST_OUTPUT_USD_PER_MILLION_TOKENS", raising=False)
    with pytest.raises(RuntimeError, match="requires both Gemini per-million-token cost rates"):
        with TestClient(app):
            pass


def test_gemini_cost_budget_is_atomic_under_concurrency(monkeypatch, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from fastapi import HTTPException
    from app.main import now, reserve_gemini_call
    path = tmp_path / "gemini-budget-concurrency.db"
    monkeypatch.setattr("app.main.DB_PATH", path)
    monkeypatch.setenv("GEMINI_COST_INPUT_USD_PER_MILLION_TOKENS", "1")
    monkeypatch.setenv("GEMINI_COST_OUTPUT_USD_PER_MILLION_TOKENS", "1")
    monkeypatch.setenv("GEMINI_DAILY_BUDGET_USD", "0.002")
    with TestClient(app):
        with sqlite3.connect(path) as db:
            db.executemany("INSERT INTO run_jobs VALUES (?, 'alice', '{}', ?)", [(f"budget-race-{i}", now()) for i in range(12)])

        def reserve(index):
            try:
                reserve_gemini_call(f"budget-race-{index}", "gemini-3.8-flash", max_input_tokens=1000, max_output_tokens=1000)
                return True
            except HTTPException as exc:
                assert exc.status_code == 429
                return False

        with ThreadPoolExecutor(max_workers=12) as executor:
            results = list(executor.map(reserve, range(12)))
        with sqlite3.connect(path) as db:
            count = db.execute("SELECT COUNT(*) FROM llm_call_usage").fetchone()[0]
    assert sum(results) == count == 1


def test_startup_migrates_legacy_workflow_and_run_snapshot_versions(monkeypatch, tmp_path):
    import json
    path = tmp_path / "legacy-workflow-versions.db"
    monkeypatch.setattr("app.main.DB_PATH", path)
    current = graph()
    legacy_snapshot = graph()
    legacy_snapshot["nodes"][1]["data"]["config"]["prompt"] = "Original queued graph"
    with TestClient(app):
        pass
    with sqlite3.connect(path) as db:
        db.execute("DELETE FROM workflow_versions")
        db.execute("DELETE FROM run_versions")
        db.execute(
            "INSERT INTO workflows (id, name, description, definition, created_at, updated_at, owner_id) VALUES (?, ?, '', ?, ?, ?, 'local')",
            ("legacy-version-workflow", "Legacy", json.dumps(current), "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"),
        )
        db.execute(
            "INSERT INTO runs VALUES (?, ?, 'succeeded', '{}', NULL, NULL, ?, ?)",
            ("legacy-version-run", "legacy-version-workflow", "2026-01-02T00:00:00+00:00", "2026-01-02T00:01:00+00:00"),
        )
        db.execute(
            "INSERT INTO run_jobs VALUES (?, 'local', ?, ?)",
            ("legacy-version-run", json.dumps(legacy_snapshot), "2026-01-02T00:00:00+00:00"),
        )
    with TestClient(app) as client:
        versions = client.get("/api/workflows/legacy-version-workflow/versions").json()
        assert [version["version_number"] for version in versions] == [2, 1]
        saved_run = client.get("/api/runs/legacy-version-run").json()
        assert saved_run["workflow_version_number"] == 2
        migrated_graph = client.get(f"/api/workflows/legacy-version-workflow/versions/{saved_run['workflow_version_id']}").json()["definition"]
        assert migrated_graph == legacy_snapshot


def test_live_worker_heartbeat_renews_lease_during_execution(monkeypatch, tmp_path):
    import asyncio
    import sqlite3
    from datetime import datetime, timezone
    path = tmp_path / "heartbeat.db"
    monkeypatch.setattr("app.main.DB_PATH", path)
    monkeypatch.setattr("app.main.WORKER_LEASE_SECONDS", 0.05)
    monkeypatch.setattr("app.main.WORKER_HEARTBEAT_SECONDS", 0.01)
    observed = []
    async def slow_with_heartbeat(*args, **kwargs):
        await asyncio.sleep(0.08)
        with sqlite3.connect(path) as db:
            expiry = db.execute("SELECT lease_until FROM run_worker_leases").fetchone()[0]
        observed.append(datetime.fromisoformat(expiry) > datetime.now(timezone.utc))
        return {"value": "done"}, []
    monkeypatch.setattr("app.main.workflow_executor.execute", slow_with_heartbeat)
    with TestClient(app) as client:
        workflow = client.post("/api/workflows", json={"name": "Heartbeat", "description": "", "definition": graph()}).json()
        run = run_until_complete(client, workflow["id"], {"input": {"name": "Ada"}})
    assert run["status"] == "succeeded"
    assert observed == [True]


def test_lost_worker_lease_cancels_execution_as_interrupted(monkeypatch, tmp_path):
    import asyncio
    import sqlite3
    import threading

    path = tmp_path / "lost-heartbeat.db"
    monkeypatch.setattr("app.main.DB_PATH", path)
    monkeypatch.setattr("app.main.WORKER_LEASE_SECONDS", 0.2)
    monkeypatch.setattr("app.main.WORKER_HEARTBEAT_SECONDS", 0.01)
    started = threading.Event()
    calls = []

    async def side_effect_in_flight(*args, **kwargs):
        calls.append("started")
        await args[3]({
            "node_id": "external", "node_name": "External call", "status": "running",
            "inputs": {}, "outputs": {}, "logs": ["Node execution started."], "duration_ms": 0,
        })
        started.set()
        await asyncio.sleep(5)
        return {"value": "should not finish"}, []

    monkeypatch.setattr("app.main.workflow_executor.execute", side_effect_in_flight)
    with TestClient(app) as client:
        workflow = client.post("/api/workflows", json={"name": "Lease loss", "description": "", "definition": graph()}).json()
        response = client.post(f"/api/workflows/{workflow['id']}/runs", json={"input": {"name": "Ada"}})
        assert response.status_code == 202
        run_id = response.json()["id"]
        assert started.wait(timeout=2)
        with sqlite3.connect(path) as db:
            db.execute("DELETE FROM run_worker_leases WHERE run_id=?", (run_id,))
        for _ in range(200):
            run = client.get(f"/api/runs/{run_id}").json()
            if run["status"] == "interrupted":
                break
            time.sleep(0.01)

    assert run["status"] == "interrupted"
    assert run["nodes"][0]["status"] == "interrupted"
    assert "side effects are uncertain" in run["error"]["message"]
    assert calls == ["started"]


def test_run_event_stream_is_owner_scoped_and_emits_live_and_terminal_states(monkeypatch, tmp_path):
    import asyncio
    import json

    monkeypatch.setattr("app.main.DB_PATH", tmp_path / "run-events.db")
    alice = "alice-events-token-with-at-least-32-bytes"
    bob = "bob-events-token-with-at-least-32-bytes"
    monkeypatch.setenv("WORKFLOW_INVITE_TOKENS", json.dumps({"alice": alice, "bob": bob}))

    async def slow_execution(*args, **kwargs):
        on_node = args[3]
        await on_node({
            "node_id": "llm", "node_name": "Model", "status": "running", "inputs": {},
            "outputs": {}, "logs": ["Node execution started."], "duration_ms": 0,
        })
        await asyncio.sleep(0.35)
        await on_node({
            "node_id": "llm", "node_name": "Model", "status": "succeeded", "inputs": {},
            "outputs": {"text": "done"}, "logs": ["Node execution completed."], "duration_ms": 1,
        })
        return {"value": "done"}, []

    monkeypatch.setattr("app.main.workflow_executor.execute", slow_execution)
    alice_headers = {"Authorization": f"Bearer {alice}"}
    bob_headers = {"Authorization": f"Bearer {bob}"}
    with TestClient(app) as client:
        workflow = client.post(
            "/api/workflows",
            json={"name": "Events", "description": "", "definition": graph()},
            headers=alice_headers,
        ).json()
        run = client.post(
            f"/api/workflows/{workflow['id']}/runs",
            json={"input": {"name": "Ada"}},
            headers=alice_headers,
        ).json()
        assert client.get(f"/api/runs/{run['id']}/events", headers=bob_headers).status_code == 404
        response = client.get(f"/api/runs/{run['id']}/events", headers=alice_headers)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    states = [json.loads(line[5:])["status"] for line in response.text.splitlines() if line.startswith("data:")]
    assert "running" in states
    assert states[-1] == "succeeded"


def test_run_event_stream_enforces_and_releases_per_user_capacity(monkeypatch, tmp_path):
    import json
    from app import main as main_module

    database = tmp_path / "event-capacity.db"
    monkeypatch.setattr("app.main.DB_PATH", database)
    monkeypatch.setattr("app.main.MAX_RUN_EVENT_STREAMS_PER_USER", 1)
    token = "capacity-token-with-at-least-32-characters"
    monkeypatch.setenv("WORKFLOW_INVITE_TOKENS", json.dumps({"alice": token}))
    headers = {"Authorization": f"Bearer {token}"}
    with TestClient(app) as client:
        workflow = client.post(
            "/api/workflows",
            json={"name": "Stream capacity", "description": "", "definition": graph()},
            headers=headers,
        ).json()
        run = run_until_complete(client, workflow["id"], {"input": {"name": "Ada"}}, headers)
        main_module._reserve_run_event_stream("alice")
        try:
            limited = client.get(f"/api/runs/{run['id']}/events", headers=headers)
            assert limited.status_code == 429
        finally:
            main_module._release_run_event_stream("alice")
        response = client.get(f"/api/runs/{run['id']}/events", headers=headers)

    assert response.status_code == 200
    assert main_module.ACTIVE_RUN_EVENT_STREAMS.get("alice", 0) == 0

    monkeypatch.setattr("app.main.MAX_RUN_EVENT_STREAMS_PER_USER", 5)
    monkeypatch.setattr("app.main.MAX_RUN_EVENT_STREAMS", 1)
    main_module._reserve_run_event_stream("bob")
    try:
        with TestClient(app) as client:
            global_limited = client.get(f"/api/runs/{run['id']}/events", headers=headers)
        assert global_limited.status_code == 429
    finally:
        main_module._release_run_event_stream("bob")
    assert main_module.ACTIVE_RUN_EVENT_STREAMS == {}


def test_run_event_stream_releases_capacity_after_client_disconnect(monkeypatch, tmp_path):
    import asyncio
    from app import main as main_module

    monkeypatch.setattr("app.main.DB_PATH", tmp_path / "event-disconnect.db")
    with TestClient(app) as client:
        workflow = client.post("/api/workflows", json={"name": "Disconnect", "description": "", "definition": graph()}).json()
        run = run_until_complete(client, workflow["id"], {"input": {"name": "Ada"}})

    async def disconnect_client():
        response = await main_module.stream_run_events(run["id"], "local")
        assert main_module.ACTIVE_RUN_EVENT_STREAMS["local"] == 1

        async def receive():
            return {"type": "http.disconnect"}

        async def send(message):
            return None

        await response(
            {"type": "http", "asgi": {"spec_version": "2.3"}, "method": "GET", "path": "/events", "headers": []},
            receive,
            send,
        )

    asyncio.run(disconnect_client())
    assert main_module.ACTIVE_RUN_EVENT_STREAMS.get("local", 0) == 0
