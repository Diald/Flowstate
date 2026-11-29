from __future__ import annotations
import re
from collections import defaultdict, deque
from typing import Any
from ..providers.registry import ProviderRegistry, providers
from .constants import MAX_NODES, MAX_LOOP_ITERATIONS, MAX_GEMINI_MODEL, PYTHON_OPERATIONS, UNAVAILABLE
from .graph import normalize_graph, reachable_node_ids
from .registry import default_node_registry
from .http_client import validate_http_url_syntax
from .http_node import SECRET_REFERENCE, _FORBIDDEN_HEADERS, _HEADER_NAME, _PUBLIC_LITERAL_HEADERS, _SENSITIVE_HEADERS

SUPPORTED = set(default_node_registry().node_types)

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

def _schema_type_matches(value: Any, expected_type: str) -> bool:
    return {
        "string": lambda item: isinstance(item, str),
        "integer": lambda item: isinstance(item, int) and not isinstance(item, bool),
        "number": lambda item: isinstance(item, (int, float)) and not isinstance(item, bool),
        "array": lambda item: isinstance(item, list),
        "object": lambda item: isinstance(item, dict),
        "boolean": lambda item: isinstance(item, bool),
    }.get(expected_type, lambda item: True)(value)


def _schema_value_errors(value: Any, schema: dict[str, Any], field_name: str) -> list[str]:
    """Check the supported JSON Schema subset used by node definitions."""
    expected_type = schema.get("type")
    if expected_type and not _schema_type_matches(value, expected_type):
        return [f"{field_name} must be a {expected_type}."]
    errors: list[str] = []
    if "enum" in schema and value not in schema["enum"]:
        choices = ", ".join(str(choice) for choice in schema["enum"])
        errors.append(f"{field_name} must be one of: {choices}.")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            errors.append(f"{field_name} must be at least {schema['minimum']}.")
        if "maximum" in schema and value > schema["maximum"]:
            errors.append(f"{field_name} must be at most {schema['maximum']}.")
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        for index, item in enumerate(value):
            errors.extend(_schema_value_errors(item, schema["items"], f"{field_name}[{index}]"))
    return errors


def _validate_graph(graph: dict[str, Any], provider_registry: ProviderRegistry, node_registry: Any) -> list[str]:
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
    edge_ids = [str(edge.get("id", "")) for edge in edges]
    if any(not edge_id for edge_id in edge_ids) or len(edge_ids) != len(set(edge_ids)):
        errors.append("Every edge must have a unique ID.")
    node_ids = set(ids)
    indegree = {node_id: 0 for node_id in node_ids}
    adjacency: dict[str, list[str]] = defaultdict(list)
    for node in nodes:
        kind = node.get("type")
        if kind not in node_registry.node_types:
            label = "unavailable" if kind in UNAVAILABLE else "unknown"
            errors.append(f"Node '{node.get('data', {}).get('label', node.get('id'))}' has {label} type '{kind}'.")
    node_by_id = {str(node.get("id")): node for node in nodes}
    for edge in edges:
        source, target = edge.get("source"), edge.get("target")
        if source not in node_ids or target not in node_ids:
            errors.append("Every edge must connect existing nodes.")
            continue
        source_type = node_by_id[source].get("type")
        source_handle = edge.get("sourceHandle")
        target_handle = edge.get("targetHandle") or "input"
        if source_type in node_registry.node_types and source_handle and source_handle not in node_registry.definition_for(source_type).output_handles:
            errors.append(f"Edge from '{source}' uses invalid output '{source_handle}'.")
        target_type = node_by_id[target].get("type")
        if target_type in node_registry.node_types and target_handle not in node_registry.definition_for(target_type).input_handles:
            errors.append(f"Edge to '{target}' uses invalid input '{target_handle}'.")
        if source_type == "condition" and source_handle not in {"true", "false"}:
            errors.append(f"Condition node '{source}' connections must use the true or false output.")
        adjacency[source].append(target)
        indegree[target] += 1
    for node in nodes:
        kind = node.get("type")
        config = node.get("data", {}).get("config", {})
        definition = node_registry.definition_for(kind) if kind in node_registry.node_types else None
        if not isinstance(config, dict):
            errors.append(f"Node '{node.get('id')}' configuration must be an object.")
            config = {}
        if definition:
            properties = definition.config_schema.get("properties", {})
            for property_name, value in config.items():
                property_schema = properties.get(property_name)
                if not property_schema:
                    continue
                errors.extend(
                    f"Node '{node.get('id')}' config field {error}"
                    for error in _schema_value_errors(value, property_schema, f"'{property_name}'")
                )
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
        if kind == "llm" and config.get("provider", "gemini") not in provider_registry.names():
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
        if kind == "agent":
            tools = config.get("tools", [])
            if not isinstance(tools, list) or any(not isinstance(tool, str) or tool not in {"calculator", "text", "http"} for tool in tools) or (isinstance(tools, list) and all(isinstance(tool, str) for tool in tools) and len(tools) != len(set(tools))):
                errors.append(f"Agent node '{node.get('id')}' tools must be a unique allowlist of calculator, text, and http.")
            steps = config.get("max_steps", 3)
            if not isinstance(steps, int) or isinstance(steps, bool) or not 1 <= steps <= 3:
                errors.append(f"Agent node '{node.get('id')}' max_steps must be between 1 and 3.")
            task = config.get("task", "")
            if not isinstance(task, str) or not task.strip() or len(task) > 2000:
                errors.append(f"Agent node '{node.get('id')}' needs a task template up to 2,000 characters.")
            if isinstance(tools, list) and "http" in tools:
                hosts = config.get("http_allowed_hosts", [])
                if not isinstance(hosts, list) or not hosts or any(not isinstance(host, str) or not host.strip() for host in hosts):
                    errors.append(f"Agent node '{node.get('id')}' HTTP tool needs exact host allowlists.")
        if kind == "http":
            method = config.get("method", "GET")
            if not isinstance(method, str) or method not in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
                errors.append(f"HTTP node '{node.get('id')}' has an unsupported method.")
            url = config.get("url", "")
            parsed_static_url = None
            if not isinstance(url, str) or not url.strip():
                errors.append(f"HTTP node '{node.get('id')}' requires a URL.")
            elif "{{" not in url:
                try:
                    parsed_static_url = validate_http_url_syntax(url)
                except ValueError as exc:
                    errors.append(f"HTTP node '{node.get('id')}' URL: {exc}")
            headers = config.get("headers", {})
            if not isinstance(headers, dict):
                errors.append(f"HTTP node '{node.get('id')}' headers must be an object.")
            else:
                has_secret_header = any(
                    isinstance(value, str) and SECRET_REFERENCE.fullmatch(value)
                    for value in headers.values()
                )
                if parsed_static_url and parsed_static_url.scheme.lower() != "https" and has_secret_header:
                    errors.append(f"HTTP node '{node.get('id')}' backend secret references require an HTTPS URL.")
                for name, value in headers.items():
                    if not isinstance(name, str) or not _HEADER_NAME.fullmatch(name) or name.lower() in _FORBIDDEN_HEADERS:
                        errors.append(f"HTTP node '{node.get('id')}' has an invalid or reserved header name.")
                    elif not isinstance(value, str):
                        errors.append(f"HTTP node '{node.get('id')}' header values must be strings.")
                    elif (name.lower() in _SENSITIVE_HEADERS or name.lower() not in _PUBLIC_LITERAL_HEADERS) and not SECRET_REFERENCE.fullmatch(value):
                        errors.append(f"HTTP node '{node.get('id')}' header '{name}' must use a backend secret reference.")
            query = config.get("query", {})
            if not isinstance(query, dict):
                errors.append(f"HTTP node '{node.get('id')}' query parameters must be an object.")
            timeout = config.get("timeout_seconds", 10)
            if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or timeout < 1 or timeout > 10:
                errors.append(f"HTTP node '{node.get('id')}' timeout must be between 1 and 10 seconds.")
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


class WorkflowValidator:
    """Validates graph shape, node configs, provider choices, and run inputs."""

    def __init__(self, provider_registry: ProviderRegistry | None = None, node_registry: Any = None) -> None:
        self.provider_registry = provider_registry or providers
        self.node_registry = node_registry or default_node_registry()

    def validate(self, graph: dict[str, Any]) -> list[str]:
        return _validate_graph(graph, self.provider_registry, self.node_registry)

    def warnings(self, graph: dict[str, Any]) -> list[str]:
        normalized = normalize_graph(graph)
        reachable = reachable_node_ids(normalized)
        warnings = []
        for node in normalized.get("nodes", []):
            node_id = str(node.get("id", ""))
            if node_id not in reachable:
                label = node.get("data", {}).get("label", node_id)
                warnings.append(f"Node '{label}' is unreachable from an Input node and will be skipped.")
        return warnings

    def prepare_input(self, graph: dict[str, Any], supplied: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
        return prepare_run_input(graph, supplied)


workflow_validator = WorkflowValidator()


def validate_graph(graph: dict[str, Any]) -> list[str]:
    """Backward-compatible helper; API code should use workflow_validator."""
    return workflow_validator.validate(graph)

