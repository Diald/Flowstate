from __future__ import annotations

import asyncio
import time
from typing import Any

from .compiler import WorkflowCompiler
from .context import ExecutionContext, NodeProgressCallback, NodeResult
from .registry import NodeRegistry, default_node_registry


class NodeExecutor:
    """Executes one registered implementation for one typed node input."""

    def __init__(self, registry: NodeRegistry) -> None:
        self.registry = registry

    async def execute(self, node_type: str, inputs: dict[str, Any], config: dict[str, Any], context: ExecutionContext) -> NodeResult:
        return await self.registry.get(node_type).execute(inputs, config, context)


class WorkflowExecutor:
    """Coordinates a compiled workflow run and reports node-level progress."""

    def __init__(self, compiler: WorkflowCompiler | None = None, registry: NodeRegistry | None = None) -> None:
        self.compiler = compiler or WorkflowCompiler()
        self.registry = registry or default_node_registry()
        self.node_executor = NodeExecutor(self.registry)

    async def execute(
        self,
        graph: dict[str, Any],
        supplied: dict[str, Any],
        run_id: str,
        on_node: NodeProgressCallback | None = None,
        reserve_provider_call: Any = None,
        user_id: str = "local",
        resume_records: list[dict[str, Any]] | None = None,
        record_provider_usage: Any = None,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        plan = self.compiler.compile(graph)
        context = ExecutionContext(run_id=run_id, supplied=supplied, reserve_provider_call=reserve_provider_call, user_id=user_id, record_provider_usage=record_provider_usage)
        records: list[dict[str, Any]] = []
        active_edges: set[int] = set()
        final: Any = None
        recovered = {record["node_id"]: record for record in (resume_records or [])}
        unknown_recovered = set(recovered) - set(plan.nodes_by_id)
        if unknown_recovered:
            raise ValueError("Run recovery snapshot contains nodes missing from the workflow graph.")
        if any(record.get("status") not in {"succeeded", "skipped"} for record in recovered.values()):
            raise ValueError("Run recovery snapshot contains an incomplete node; it cannot be replayed safely.")

        for node_id in plan.order:
            node = plan.nodes_by_id[node_id]
            kind = str(node["type"])
            if node_id in recovered:
                record = recovered[node_id]
                records.append(record)
                context.outputs[node_id] = record.get("outputs") or {}
                if record.get("status") == "succeeded":
                    if kind == "output":
                        final = context.outputs[node_id].get("value")
                    for edge_index, edge in plan.outgoing[node_id]:
                        if kind == "condition" and edge.get("sourceHandle") != context.outputs[node_id].get("branch"):
                            continue
                        active_edges.add(edge_index)
                continue
            if node_id not in plan.reachable_node_ids:
                record = {
                    "node_id": node_id,
                    "node_name": node.get("data", {}).get("label", kind),
                    "status": "skipped",
                    "inputs": {},
                    "outputs": {},
                    "logs": ["Skipped because no directed path reaches this node from an Input node."],
                    "duration_ms": 0,
                }
                records.append(record)
                if on_node:
                    await on_node(record)
                continue
            config = node.get("data", {}).get("config", {})
            live_inputs = [(index, edge) for index, edge in plan.incoming[node_id] if index in active_edges]
            if plan.incoming[node_id] and not live_inputs:
                record = {
                    "node_id": node_id,
                    "node_name": node.get("data", {}).get("label", kind),
                    "status": "skipped",
                    "inputs": {},
                    "outputs": {},
                    "logs": ["Skipped because no active branch reached this node."],
                    "duration_ms": 0,
                }
                records.append(record)
                if on_node:
                    await on_node(record)
                continue

            node_inputs: dict[str, Any] = {}
            for _, edge in live_inputs:
                source_output = context.outputs.get(str(edge["source"]), {})
                handle = edge.get("sourceHandle") or "value"
                node_inputs[edge.get("targetHandle") or "input"] = source_output.get(handle)

            node_started = time.perf_counter()
            try:
                if on_node:
                    await on_node({
                        "node_id": node_id,
                        "node_name": node.get("data", {}).get("label", kind),
                        "status": "running",
                        "inputs": node_inputs,
                        "outputs": {},
                        "logs": ["Node execution started."],
                        "duration_ms": 0,
                        "provider_metadata": None,
                    })
                result = await self.node_executor.execute(kind, node_inputs, config, context)
                observed_inputs = result.inputs if result.inputs is not None else node_inputs
                context.outputs[node_id] = result.outputs
                if kind == "output":
                    final = result.outputs.get("value")
                record = {
                    "node_id": node_id,
                    "node_name": node.get("data", {}).get("label", kind),
                    "status": "succeeded",
                    "inputs": observed_inputs,
                    "outputs": result.outputs,
                    "logs": result.logs,
                    "duration_ms": (result.provider_metadata or {}).get("latency_ms") or round((time.perf_counter() - node_started) * 1000),
                    "provider_metadata": result.provider_metadata,
                }
                records.append(record)
                if on_node:
                    await on_node(record)
                for edge_index, edge in plan.outgoing[node_id]:
                    if kind == "condition" and edge.get("sourceHandle") != result.outputs.get("branch"):
                        continue
                    active_edges.add(edge_index)
            except asyncio.CancelledError:
                record = {
                    "node_id": node_id,
                    "node_name": node.get("data", {}).get("label", kind),
                    "status": "cancelled",
                    "inputs": node_inputs,
                    "outputs": {},
                    "error": {"message": "Node execution cancelled by user."},
                    "logs": ["Node execution cancelled by user."],
                    "duration_ms": round((time.perf_counter() - node_started) * 1000),
                    "provider_metadata": None,
                }
                records.append(record)
                if on_node:
                    await on_node(record)
                raise
            except Exception as exc:
                record = {
                    "node_id": node_id,
                    "node_name": node.get("data", {}).get("label", kind),
                    "status": "failed",
                    "inputs": node_inputs,
                    "outputs": {},
                    "error": {"message": str(exc)},
                    "logs": ["Node execution failed."],
                    "duration_ms": round((time.perf_counter() - node_started) * 1000),
                    "provider_metadata": None,
                }
                records.append(record)
                if on_node:
                    await on_node(record)
                exc.execution_records = records
                raise

        return {"value": final}, records
