from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .context import NodeImplementation
from .nodes import ConditionNode, InputNode, LLMNode, LoopNode, MockLLMNode, OutputNode, PythonNode
from .http_node import HTTPNode
from .agent_node import AgentNode


@dataclass(frozen=True)
class NodeDefinition:
    """Typed catalogue metadata paired with the executable node contract."""

    type_id: str
    title: str
    implementation: NodeImplementation = field(compare=False, repr=False)
    input_handles: tuple[str, ...] = ("input",)
    output_handles: tuple[str, ...] = ()
    config_schema: dict[str, Any] = field(default_factory=lambda: {"type": "object", "properties": {}})


class NodeRegistry:
    """Maps node type IDs to metadata, validation schema, handles, and implementation."""

    def __init__(self, definitions: dict[str, NodeDefinition | NodeImplementation] | None = None) -> None:
        self._definitions: dict[str, NodeDefinition] = {}
        for type_id, definition in (definitions or {}).items():
            if isinstance(definition, NodeDefinition):
                self.register(definition)
            else:
                self.register(NodeDefinition(type_id=type_id, title=type_id, implementation=definition))

    def register(self, definition: NodeDefinition) -> None:
        if definition.type_id in self._definitions:
            raise ValueError(f"Node type '{definition.type_id}' is already registered.")
        self._definitions[definition.type_id] = definition

    def get(self, node_type: str) -> NodeImplementation:
        return self.definition_for(node_type).implementation

    def definition_for(self, node_type: str) -> NodeDefinition:
        try:
            return self._definitions[node_type]
        except KeyError as exc:
            raise ValueError(f"No definition is registered for node type '{node_type}'.") from exc

    @property
    def definitions(self) -> tuple[NodeDefinition, ...]:
        return tuple(self._definitions[node_type] for node_type in self.node_types)

    @property
    def node_types(self) -> tuple[str, ...]:
        return tuple(sorted(self._definitions))


def default_node_registry() -> NodeRegistry:
    return NodeRegistry({
        "input": NodeDefinition("input", "Input", InputNode(), (), ("value",), {
            "type": "object", "properties": {"fields": {"type": "array", "items": {"type": "object"}}},
        }),
        "mock_llm": NodeDefinition("mock_llm", "Mock LLM", MockLLMNode(), ("input",), ("text",), {
            "type": "object", "properties": {"prompt": {"type": "string"}},
        }),
        "llm": NodeDefinition("llm", "LLM", LLMNode(), ("input",), ("text",), {
            "type": "object", "properties": {
                "provider": {"type": "string"}, "model": {"type": "string"},
                "prompt": {"type": "string"}, "system_prompt": {"type": "string"},
                "temperature": {"type": "number", "minimum": 0, "maximum": 2},
                "max_output_tokens": {"type": "integer", "minimum": 1, "maximum": 256},
            },
        }),
        "python": NodeDefinition("python", "Python operations", PythonNode(), ("input",), ("value",), {
            "type": "object", "properties": {"operation": {"type": "string", "enum": ["uppercase", "lowercase", "trim", "word_count", "length", "json_get", "sum", "join", "split"]}},
        }),
        "agent": NodeDefinition("agent", "Agent", AgentNode(), ("input",), ("answer", "steps", "tool_calls", "stop_reason"), {
            "type": "object", "properties": {
                "task": {"type": "string"}, "system_prompt": {"type": "string"},
                "tools": {"type": "array", "items": {"type": "string", "enum": ["calculator", "text", "http"]}},
                "http_allowed_hosts": {"type": "array", "items": {"type": "string"}},
                "max_steps": {"type": "integer", "minimum": 1, "maximum": 3},
            },
        }),
        "http": NodeDefinition("http", "HTTP request", HTTPNode(), ("input",), ("value",), {
            "type": "object", "properties": {
                "method": {"type": "string", "enum": ["GET", "POST", "PUT", "PATCH", "DELETE"]},
                "url": {"type": "string"}, "headers": {"type": "object"},
                "query": {"type": "object"}, "timeout_seconds": {"type": "number", "minimum": 1, "maximum": 10},
            },
        }),
        "condition": NodeDefinition("condition", "Condition", ConditionNode(), ("input",), ("true", "false"), {
            "type": "object", "properties": {"operator": {"type": "string", "enum": ["eq", "neq", "gt", "gte", "lt", "lte", "truthy", "falsy", "exists"]}},
        }),
        "loop": NodeDefinition("loop", "Loop", LoopNode(), ("input",), ("value",), {
            "type": "object", "properties": {"max_iterations": {"type": "integer", "minimum": 1, "maximum": 20}},
        }),
        "output": NodeDefinition("output", "Output", OutputNode(), ("input",), (), {
            "type": "object", "properties": {"value": {"type": "string"}},
        }),
    })
