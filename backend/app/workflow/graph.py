from __future__ import annotations
from collections import defaultdict, deque
from typing import Any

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
    default_outputs = {"input": "value", "mock_llm": "text", "llm": "text", "loop": "value", "python": "value"}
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


def reachable_node_ids(graph: dict[str, Any]) -> frozenset[str]:
    """Return nodes connected by a directed path from the workflow Input."""
    normalized = normalize_graph(graph)
    nodes = normalized.get("nodes", [])
    ids = {str(node.get("id", "")) for node in nodes}
    starts = [str(node.get("id", "")) for node in nodes if node.get("type") == "input"]
    adjacency: dict[str, list[str]] = defaultdict(list)
    for edge in normalized.get("edges", []):
        source, target = str(edge.get("source", "")), str(edge.get("target", ""))
        if source in ids and target in ids:
            adjacency[source].append(target)
    reachable: set[str] = set()
    queue = deque(starts)
    while queue:
        node_id = queue.popleft()
        if node_id in reachable:
            continue
        reachable.add(node_id)
        queue.extend(adjacency[node_id])
    return frozenset(reachable)

