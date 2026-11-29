import asyncio

import pytest

from app.workflow.compiler import WorkflowCompiler
from app.workflow.context import NodeResult
from app.workflow.executor import WorkflowExecutor
from app.workflow.registry import NodeDefinition, NodeRegistry, default_node_registry
from app.workflow.validator import SUPPORTED, WorkflowValidator


def simple_graph():
    return {
        "nodes": [
            {"id": "output", "type": "output", "data": {"kind": "output", "label": "Output", "config": {}}},
            {"id": "model", "type": "mock_llm", "data": {"kind": "mock_llm", "label": "Mock", "config": {"prompt": "Hello"}}},
            {"id": "input", "type": "input", "data": {"kind": "input", "label": "Input", "config": {}}},
        ],
        "edges": [
            {"id": "e1", "source": "input", "sourceHandle": "value", "target": "model", "targetHandle": "input"},
            {"id": "e2", "source": "model", "sourceHandle": "text", "target": "output", "targetHandle": "input"},
        ],
    }


def test_compiler_normalizes_and_orders_graph():
    plan = WorkflowCompiler().compile(simple_graph())
    assert plan.order == ("input", "model", "output")
    assert plan.nodes_by_id["input"]["type"] == "input"
    assert len(plan.incoming["output"]) == 1
    assert plan.reachable_node_ids == frozenset({"input", "model", "output"})


def test_compiler_rejects_cycles_even_without_validator():
    graph = simple_graph()
    graph["edges"].append({"id": "cycle", "source": "output", "target": "input"})
    with pytest.raises(ValueError, match="Cycles are not supported"):
        WorkflowCompiler().compile(graph)


def test_node_registry_lists_every_implemented_node():
    registry = default_node_registry()
    assert registry.node_types == ("agent", "condition", "http", "input", "llm", "loop", "mock_llm", "output", "python")
    assert SUPPORTED == set(registry.node_types)


def test_executor_dispatches_through_an_injected_node_registry():
    class CustomOutput:
        async def execute(self, inputs, config, context):
            return NodeResult({"value": "from registry"}, ["custom node"])

    executor = WorkflowExecutor(registry=NodeRegistry({
        "input": default_node_registry().get("input"),
        "output": CustomOutput(),
    }))
    graph = {
        "nodes": [
            {"id": "input", "type": "input", "data": {"kind": "input", "label": "Input", "config": {}}},
            {"id": "out", "type": "output", "data": {"kind": "output", "label": "Out", "config": {}}},
        ],
        "edges": [{"id": "edge", "source": "input", "sourceHandle": "value", "target": "out", "targetHandle": "input"}],
    }
    result, records = asyncio.run(executor.execute(graph, {}, "test-run"))
    assert result == {"value": "from registry"}
    assert records[-1]["logs"] == ["custom node"]


def test_workflow_validator_is_a_separate_component():
    assert WorkflowValidator().validate(simple_graph()) == []


def test_registry_exposes_typed_handles_and_configuration_schemas():
    registry = default_node_registry()
    condition = registry.definition_for("condition")
    python = registry.definition_for("python")
    assert condition.input_handles == ("input",)
    assert condition.output_handles == ("true", "false")
    assert condition.config_schema["properties"]["operator"]["enum"]
    assert python.output_handles == ("value",)


def test_validator_uses_registry_handles_and_config_schema():
    graph = simple_graph()
    graph["edges"][0]["targetHandle"] = "missing"
    errors = WorkflowValidator().validate(graph)
    assert any("invalid input 'missing'" in error for error in errors)

    graph = simple_graph()
    graph["nodes"][1]["data"]["config"]["prompt"] = 42
    errors = WorkflowValidator().validate(graph)
    assert any("config field 'prompt' must be a string" in error for error in errors)


@pytest.mark.parametrize("edge_ids", [("same", "same"), ("first", "")])
def test_validator_rejects_missing_or_duplicate_edge_ids(edge_ids):
    graph = simple_graph()
    graph["edges"][0]["id"], graph["edges"][1]["id"] = edge_ids
    errors = WorkflowValidator().validate(graph)
    assert "Every edge must have a unique ID." in errors


def test_unreachable_node_is_a_warning_and_executor_never_runs_it():
    calls = []

    class SideEffectNode:
        async def execute(self, inputs, config, context):
            calls.append("executed")
            return NodeResult({"value": "unexpected"})

    graph = simple_graph()
    graph["nodes"].append({
        "id": "orphan", "type": "http", "data": {"kind": "http", "label": "Detached request", "config": {}}
    })
    warnings = WorkflowValidator().warnings(graph)
    assert warnings == ["Node 'Detached request' is unreachable from an Input node and will be skipped."]

    registry = default_node_registry()
    registry.register(NodeDefinition("side_effect", "Side effect", SideEffectNode()))
    graph["nodes"][-1]["type"] = "side_effect"
    graph["nodes"][-1]["data"]["kind"] = "side_effect"
    result, records = asyncio.run(WorkflowExecutor(registry=registry).execute(graph, {"text": "test"}, "run-orphan"))

    orphan = next(record for record in records if record["node_id"] == "orphan")
    assert orphan["status"] == "skipped"
    assert "no directed path" in orphan["logs"][0]
    assert calls == []
    assert result["value"] == "Mock response: Hello"
