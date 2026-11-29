import asyncio
import json

import pytest

from app.providers.base import ProviderResult
from app.providers.registry import providers
from app.workflow.agent_node import AgentNode
from app.workflow.context import ExecutionContext


class ScriptedProvider:
    name = "gemini"

    def __init__(self, outputs):
        self.outputs = list(outputs)
        self.prompts = []

    async def generate(self, **kwargs):
        self.prompts.append(kwargs)
        return ProviderResult(self.outputs.pop(0), "gemini", kwargs["model"], 7, 3, 2)


def run(node, config, provider, reserve=None):
    original = providers.get("gemini")
    providers.register(provider)
    try:
        context = ExecutionContext("run-1", {"text": "2 + 3"}, reserve_provider_call=reserve)
        context.outputs["input"] = {"value": {"text": "2 + 3"}}
        return asyncio.run(node.execute({}, config, context))
    finally:
        providers.register(original)


def test_agent_returns_final_answer_and_usage_metadata():
    provider = ScriptedProvider(['{"type":"final","answer":"done"}'])
    reservations = []
    result = run(AgentNode(), {"task": "{{nodes.input.value.text}}", "tools": ["calculator"]}, provider, lambda *args: reservations.append(args))
    assert result.outputs["answer"] == "done"
    assert result.outputs["stop_reason"] == "final_response"
    assert result.provider_metadata["agent_steps"] == 1
    assert result.provider_metadata["input_tokens"] == 3
    assert len(reservations) == 1
    assert "calculator" in provider.prompts[0]["system_prompt"]


def test_agent_runs_only_configured_tool_and_records_trace():
    provider = ScriptedProvider([
        '{"type":"tool_call","tool":"calculator","arguments":{"expression":"2+3*4"}}',
        '{"type":"final","answer":"14"}',
    ])
    result = run(AgentNode(), {"task": "Calculate", "tools": ["calculator"], "max_steps": 2}, provider)
    assert result.outputs["answer"] == "14"
    assert result.outputs["tool_calls"][0]["result"] == {"value": 14}
    assert json.loads(provider.prompts[1]["prompt"])["history"][0]["result"] == {"value": 14}


def test_agent_rejects_unconfigured_tool_without_invoking_it():
    provider = ScriptedProvider(['{"type":"tool_call","tool":"http","arguments":{"url":"https://example.com"}}'])
    with pytest.raises(ValueError, match="not enabled"):
        run(AgentNode(), {"task": "fetch", "tools": ["calculator"]}, provider)


def test_agent_stops_at_hard_step_limit_and_reserves_each_call():
    provider = ScriptedProvider(['{"type":"tool_call","tool":"calculator","arguments":{"expression":"1+1"}}'] * 3)
    reservations = []
    result = run(AgentNode(), {"task": "repeat", "tools": ["calculator"], "max_steps": 3}, provider, lambda *args: reservations.append(args))
    assert result.outputs["stop_reason"] == "max_steps"
    assert len(result.outputs["steps"]) == 3
    assert len(reservations) == 3


def test_agent_provider_errors_are_sanitized():
    class LeakyProvider:
        name = "gemini"
        async def generate(self, **kwargs):
            raise RuntimeError("private-agent-token")

    with pytest.raises(RuntimeError, match="Agent provider request failed") as error:
        run(AgentNode(), {"task": "summarize", "tools": []}, LeakyProvider())
    assert "private-agent-token" not in str(error.value)


def test_agent_http_tool_requires_exact_node_host_allowlist_before_request():
    provider = ScriptedProvider(['{"type":"tool_call","tool":"http","arguments":{"url":"https://other.example/path"}}'])
    with pytest.raises(ValueError, match="exact host allowlist"):
        run(AgentNode(), {"task": "fetch", "tools": ["http"], "http_allowed_hosts": ["api.example.com"]}, provider)


def test_calculator_rejects_calls_and_non_arithmetic_syntax():
    provider = ScriptedProvider(['{"type":"tool_call","tool":"calculator","arguments":{"expression":"__import__(\\"os\\")"}}'])
    with pytest.raises(ValueError, match="arithmetic only"):
        run(AgentNode(), {"task": "calculate", "tools": ["calculator"]}, provider)


def test_agent_rejects_non_json_model_action():
    provider = ScriptedProvider(["Here is the answer: done"])
    with pytest.raises(ValueError, match="invalid action JSON"):
        run(AgentNode(), {"task": "answer", "tools": []}, provider)


def test_agent_requires_http_allowlist_even_for_direct_runtime_use():
    provider = ScriptedProvider([])
    with pytest.raises(ValueError, match="http_allowed_hosts"):
        run(AgentNode(), {"task": "fetch", "tools": ["http"]}, provider)


def test_agent_http_tool_reuses_http_node_policy_and_never_accepts_model_headers(monkeypatch):
    from app.workflow.http_node import HTTPNode

    calls = []
    def requester(method, url, headers, body, timeout):
        calls.append((method, url, headers, body, timeout))
        return 200, "application/json", b'{"ok":true}'

    provider = ScriptedProvider([
        '{"type":"tool_call","tool":"http","arguments":{"url":"https://api.example.com/v1","method":"GET","headers":{"Authorization":"Bearer leak"}}}',
        '{"type":"final","answer":"fetched"}',
    ])
    node = AgentNode(http_node=HTTPNode(requester=requester))
    result = run(node, {"task": "fetch", "tools": ["http"], "http_allowed_hosts": ["api.example.com"], "max_steps": 2}, provider)
    assert result.outputs["answer"] == "fetched"
    assert calls[0][0] == "GET"
    assert calls[0][2] == {"Accept": "application/json"}
    assert calls[0][3] is None


def test_validator_reports_invalid_agent_tool_types_without_crashing():
    from app.workflow.validator import WorkflowValidator
    graph = {
        "nodes": [
            {"id": "agent", "type": "agent", "data": {"kind": "agent", "label": "Agent", "config": {"task": "do work", "tools": [{}]}}},
        ],
        "edges": [],
    }
    errors = WorkflowValidator().validate(graph)
    assert any("tools must be a unique allowlist" in error for error in errors)


def test_agent_budget_rejection_is_readable_and_prevents_provider_call():
    from fastapi import HTTPException

    provider = ScriptedProvider(['{"type":"final","answer":"should not run"}'])

    def reject_budget(*args):
        raise HTTPException(429, detail="Configured shared Gemini daily cost budget would be exceeded by this call.")

    with pytest.raises(RuntimeError, match="Configured shared Gemini daily cost budget"):
        run(AgentNode(), {"task": "answer", "tools": []}, provider, reject_budget)
    assert provider.prompts == []
