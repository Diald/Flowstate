from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Any

from .graph import normalize_graph, reachable_node_ids


@dataclass(frozen=True)
class ExecutionPlan:
    """A normalized DAG and its deterministic topological execution order."""

    graph: dict[str, Any]
    nodes_by_id: dict[str, dict[str, Any]]
    order: tuple[str, ...]
    reachable_node_ids: frozenset[str]
    incoming: dict[str, tuple[tuple[int, dict[str, Any]], ...]]
    outgoing: dict[str, tuple[tuple[int, dict[str, Any]], ...]]


class WorkflowCompiler:
    def compile(self, graph: dict[str, Any]) -> ExecutionPlan:
        normalized = normalize_graph(graph)
        nodes = normalized.get("nodes", [])
        edges = normalized.get("edges", [])
        nodes_by_id = {str(node["id"]): node for node in nodes}
        incoming: dict[str, list[tuple[int, dict[str, Any]]]] = defaultdict(list)
        outgoing: dict[str, list[tuple[int, dict[str, Any]]]] = defaultdict(list)
        indegree = {node_id: 0 for node_id in nodes_by_id}
        for edge_index, edge in enumerate(edges):
            source, target = str(edge["source"]), str(edge["target"])
            incoming[target].append((edge_index, edge))
            outgoing[source].append((edge_index, edge))
            indegree[target] += 1

        ready = deque(node_id for node_id in nodes_by_id if indegree[node_id] == 0)
        order: list[str] = []
        while ready:
            node_id = ready.popleft()
            order.append(node_id)
            for _, edge in outgoing[node_id]:
                target = str(edge["target"])
                indegree[target] -= 1
                if indegree[target] == 0:
                    ready.append(target)
        if len(order) != len(nodes_by_id):
            raise ValueError("Cycles are not supported. Use the bounded Loop node to process a collection.")

        return ExecutionPlan(
            graph=normalized,
            nodes_by_id=nodes_by_id,
            order=tuple(order),
            reachable_node_ids=reachable_node_ids(normalized),
            incoming={node_id: tuple(incoming[node_id]) for node_id in nodes_by_id},
            outgoing={node_id: tuple(outgoing[node_id]) for node_id in nodes_by_id},
        )
