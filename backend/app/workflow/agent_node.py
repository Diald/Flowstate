from __future__ import annotations

import ast
import json
import math
import operator
from typing import Any
from urllib.parse import urlsplit

from ..providers.registry import providers
from .context import ExecutionContext, NodeResult
from .constants import MAX_GEMINI_MODEL, MAX_AGENT_STEPS
from .expressions import resolve
from .http_node import HTTPNode

_ALLOWED_TOOLS = {"calculator", "text", "http"}
_CALC_BINOPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod, ast.Pow: operator.pow}
_CALC_UNARY = {ast.UAdd: operator.pos, ast.USub: operator.neg}


def _calculate(expression: str) -> int | float:
    if not isinstance(expression, str) or len(expression) > 200:
        raise ValueError("Calculator expression must be a string up to 200 characters.")
    try:
        tree = ast.parse(expression, mode="eval")
    except SyntaxError as exc:
        raise ValueError("Calculator expression is invalid.") from exc

    def visit(node: ast.AST, depth: int = 0) -> int | float:
        if depth > 20:
            raise ValueError("Calculator expression is too complex.")
        if isinstance(node, ast.Expression):
            return visit(node.body, depth + 1)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            value = node.value
        elif isinstance(node, ast.BinOp) and type(node.op) in _CALC_BINOPS:
            left, right = visit(node.left, depth + 1), visit(node.right, depth + 1)
            if isinstance(node.op, ast.Pow) and abs(right) > 8:
                raise ValueError("Calculator exponent is limited to 8.")
            value = _CALC_BINOPS[type(node.op)](left, right)
        elif isinstance(node, ast.UnaryOp) and type(node.op) in _CALC_UNARY:
            value = _CALC_UNARY[type(node.op)](visit(node.operand, depth + 1))
        else:
            raise ValueError("Calculator supports numeric arithmetic only.")
        if abs(value) > 1e15 or (isinstance(value, float) and not math.isfinite(value)):
            raise ValueError("Calculator result is outside the supported range.")
        return value

    return visit(tree)


class AgentNode:
    """Small tool-using agent; all capabilities are explicit and bounded."""

    def __init__(self, http_node: HTTPNode | None = None) -> None:
        self.http_node = http_node or HTTPNode()

    async def execute(self, inputs: dict[str, Any], config: dict[str, Any], context: ExecutionContext) -> NodeResult:
        task_template = config.get("task", "")
        task = resolve(task_template, context.outputs, strict=True)
        if not isinstance(task, str) or not task.strip() or len(task) > 2000:
            raise ValueError("Agent task must resolve to 1–2,000 characters.")
        system = config.get("system_prompt", "")
        if not isinstance(system, str) or len(system) > 500:
            raise ValueError("Agent system instructions are limited to 500 characters.")
        tools_config = config.get("tools", [])
        if not isinstance(tools_config, list) or any(not isinstance(tool, str) or tool not in _ALLOWED_TOOLS for tool in tools_config) or (all(isinstance(tool, str) for tool in tools_config) and len(tools_config) != len(set(tools_config))):
            raise ValueError("Agent tools must be a unique list selected from calculator, text, and http.")
        if "http" in tools_config:
            hosts = config.get("http_allowed_hosts", [])
            if not isinstance(hosts, list) or not hosts or any(not isinstance(host, str) or not host.strip() for host in hosts):
                raise ValueError("Configure exact http_allowed_hosts before enabling the Agent HTTP tool.")
            allowed_hosts = {host.strip().encode("idna").decode("ascii").lower().rstrip(".") for host in hosts}
        else:
            allowed_hosts = set()
        max_steps = config.get("max_steps", 3)
        if isinstance(max_steps, bool) or not isinstance(max_steps, int) or not 1 <= max_steps <= MAX_AGENT_STEPS:
            raise ValueError(f"Agent max_steps must be between 1 and {MAX_AGENT_STEPS}.")
        model = MAX_GEMINI_MODEL
        transcript: list[dict[str, Any]] = []
        trace: list[dict[str, Any]] = []
        total_latency = 0
        input_tokens = output_tokens = 0
        stop_reason = "max_steps"
        answer = "Agent stopped after reaching its step limit."
        provider = providers.get(str(config.get("provider", "gemini")))
        if provider.name != "gemini":
            raise ValueError("Agent currently supports the configured Gemini provider only.")
        tool_specs = {
            "calculator": '{"expression":"2 + 2"}',
            "text": '{"operation":"uppercase|lowercase|trim|word_count","text":"..."}',
            "http": '{"url":"https://allowlisted-host/path","method":"GET|POST","query":{},"body":null}',
        }
        allowed_description = "; ".join(f"{name} arguments {tool_specs[name]}" for name in tools_config) if tools_config else "no tools"
        instruction = (
            f"{system.strip()}\n\n" if system.strip() else ""
        ) + (
            "You are a bounded workflow agent. Return exactly one JSON object per turn. "
            "To finish use {\"type\":\"final\",\"answer\":\"...\"}. "
            "To call a tool use {\"type\":\"tool_call\",\"tool\":\"...\",\"arguments\":{...}}. "
            f"Available tools and arguments: {allowed_description}. Never request another tool than listed. "
            "HTTP calls cannot set headers and must use an exact host allowlisted in this node."
        )
        for step in range(1, max_steps + 1):
            prompt = json.dumps({"task": task, "history": transcript}, ensure_ascii=False, separators=(",", ":"))
            if len(prompt) > 8000:
                raise ValueError("Agent conversation exceeded the 8,000 character limit.")
            if context.reserve_provider_call:
                max_input_tokens = len(prompt.encode("utf-8")) + len(instruction.encode("utf-8")) + 512
                context.reserve_provider(model, max_input_tokens, 256)
            try:
                generated = await provider.generate(
                    prompt=prompt, system_prompt=instruction, model=model, temperature=0,
                    max_output_tokens=256, timeout_seconds=30,
                )
            except Exception:
                # Keep provider request details and credentials out of persisted run errors.
                raise RuntimeError("Agent provider request failed. Check provider configuration and backend logs.") from None
            if context.record_provider_usage:
                context.record_provider_usage(context.run_id, generated.input_tokens, generated.output_tokens)
            total_latency += generated.latency_ms
            input_tokens = (input_tokens or 0) + (generated.input_tokens or 0)
            output_tokens = (output_tokens or 0) + (generated.output_tokens or 0)
            if len(generated.text) > 4000:
                raise ValueError("Agent response exceeded the 4,000 character limit.")
            try:
                action = json.loads(generated.text)
            except json.JSONDecodeError as exc:
                raise ValueError("Agent returned invalid action JSON.") from exc
            if not isinstance(action, dict):
                raise ValueError("Agent action must be a JSON object.")
            if action.get("type") == "final":
                final = action.get("answer")
                if not isinstance(final, str) or len(final) > 4000:
                    raise ValueError("Agent final answer must be a string up to 4,000 characters.")
                answer, stop_reason = final, "final_response"
                trace.append({"step": step, "type": "final", "answer": answer})
                break
            if action.get("type") != "tool_call":
                raise ValueError("Agent action type must be final or tool_call.")
            tool_name, arguments = action.get("tool"), action.get("arguments", {})
            if tool_name not in tools_config:
                raise ValueError("Agent requested a tool that is not enabled for this node.")
            if not isinstance(arguments, dict):
                raise ValueError("Agent tool arguments must be a JSON object.")
            result = await self._invoke_tool(tool_name, arguments, context, allowed_hosts)
            safe_call = {"step": step, "type": "tool_call", "tool": tool_name, "arguments": arguments, "result": result}
            trace.append(safe_call)
            transcript.append({"tool": tool_name, "arguments": arguments, "result": result})
        metadata = {"provider": provider.name, "model": model, "latency_ms": total_latency, "input_tokens": input_tokens, "output_tokens": output_tokens, "agent_steps": len(trace), "stop_reason": stop_reason}
        return NodeResult(
            {"answer": answer, "steps": trace, "tool_calls": [item for item in trace if item["type"] == "tool_call"], "stop_reason": stop_reason},
            trace,
            {"task": task, "tools": tools_config},
            metadata,
        )

    async def _invoke_tool(self, name: str, arguments: dict[str, Any], context: ExecutionContext, allowed_hosts: set[str]) -> Any:
        if name == "calculator":
            expression = arguments.get("expression")
            return {"value": _calculate(expression)}
        if name == "text":
            operation, value = arguments.get("operation"), arguments.get("text")
            if operation not in {"uppercase", "lowercase", "trim", "word_count"} or not isinstance(value, str) or len(value) > 4000:
                raise ValueError("Text tool accepts a supported operation and text up to 4,000 characters.")
            result = {"uppercase": value.upper(), "lowercase": value.lower(), "trim": value.strip(), "word_count": len(value.split())}[operation]
            return {"value": result}
        if name == "http":
            url, method = arguments.get("url"), arguments.get("method", "GET")
            if not isinstance(url, str) or not isinstance(method, str) or method.upper() not in {"GET", "POST"}:
                raise ValueError("Agent HTTP tool supports GET or POST with a URL.")
            parsed = urlsplit(url)
            host = (parsed.hostname or "").encode("idna").decode("ascii").lower().rstrip(".")
            if host not in allowed_hosts:
                raise ValueError("Agent HTTP destination is not in this node's exact host allowlist.")
            result = await self.http_node.execute({}, {
                "method": method.upper(), "url": url, "headers": {"Accept": "application/json"},
                "query": arguments.get("query", {}), "body": arguments.get("body"), "timeout_seconds": 10,
            }, context)
            return result.outputs
        raise ValueError("Agent tool is not supported.")
