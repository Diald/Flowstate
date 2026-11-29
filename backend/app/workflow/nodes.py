from __future__ import annotations

from typing import Any

from ..providers.registry import providers
from .constants import MAX_GEMINI_MODEL, MAX_LOOP_ITERATIONS, MAX_OUTPUT_TOKENS, MAX_PROMPT_CHARS, MAX_SYSTEM_PROMPT_CHARS
from .context import ExecutionContext, NodeResult
from .expressions import condition_passes, resolve


class InputNode:
    async def execute(self, inputs: dict[str, Any], config: dict[str, Any], context: ExecutionContext) -> NodeResult:
        return NodeResult({"value": context.supplied}, ["Executed input node."], {"supplied": context.supplied})


class MockLLMNode:
    async def execute(self, inputs: dict[str, Any], config: dict[str, Any], context: ExecutionContext) -> NodeResult:
        template = config.get("prompt", "Mock response: {{nodes.input.value}}")
        rendered = resolve(template, context.outputs)
        return NodeResult({"text": f"Mock response: {rendered}"}, ["Executed mock_llm node."], {"prompt": rendered})


class LLMNode:
    async def execute(self, inputs: dict[str, Any], config: dict[str, Any], context: ExecutionContext) -> NodeResult:
        prompt = resolve(config.get("prompt", ""), context.outputs, strict=True)
        system_prompt = resolve(config.get("system_prompt", ""), context.outputs, strict=True)
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("LLM node needs a prompt template.")
        if len(prompt) > MAX_PROMPT_CHARS:
            raise ValueError(f"LLM prompt exceeds the {MAX_PROMPT_CHARS} character test limit.")
        if not isinstance(system_prompt, str) or len(system_prompt) > MAX_SYSTEM_PROMPT_CHARS:
            raise ValueError(f"LLM system instructions exceed the {MAX_SYSTEM_PROMPT_CHARS} character test limit.")
        provider_name = config.get("provider", "gemini")
        model = config.get("model", MAX_GEMINI_MODEL)
        temperature = min(2.0, max(0.0, float(config.get("temperature", 1.0))))
        max_tokens = min(MAX_OUTPUT_TOKENS, max(1, int(config.get("max_output_tokens", 128))))
        timeout = min(120.0, max(1.0, float(config.get("timeout_seconds", 30))))
        if provider_name == "gemini" and context.reserve_provider_call:
            max_input_tokens = len(prompt.encode("utf-8")) + len(system_prompt.encode("utf-8")) + 256
            context.reserve_provider(model, max_input_tokens, max_tokens)
        try:
            generated = await providers.get(provider_name).generate(
                prompt=prompt, system_prompt=str(system_prompt), model=model,
                temperature=temperature, max_output_tokens=max_tokens, timeout_seconds=timeout,
            )
        except Exception:
            # Provider exceptions can contain request details or credentials.
            raise RuntimeError("LLM provider request failed. Check provider configuration and backend logs.") from None
        if provider_name == "gemini" and context.record_provider_usage:
            context.record_provider_usage(context.run_id, generated.input_tokens, generated.output_tokens)
        metadata = {
            "provider": generated.provider,
            "model": generated.model,
            "latency_ms": generated.latency_ms,
            "input_tokens": generated.input_tokens,
            "output_tokens": generated.output_tokens,
        }
        return NodeResult(
            {"text": generated.text, "provider": generated.provider, "model": generated.model},
            ["Executed llm node."],
            {"prompt": prompt, "system_prompt": system_prompt},
            metadata,
        )


class PythonNode:
    async def execute(self, inputs: dict[str, Any], config: dict[str, Any], context: ExecutionContext) -> NodeResult:
        value = inputs.get("input", context.supplied)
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
        elif operation == "join":
            if not isinstance(value, list) or any(not isinstance(item, (str, int, float, bool)) for item in value):
                raise ValueError("Python operation 'join' expects a list of simple values.")
            result_value = str(config.get("separator", ", ")).join(str(item) for item in value)
        else:
            raise ValueError(f"Python operation '{operation}' is unsupported.")
        return NodeResult({"value": result_value}, [f"Executed predefined Python operation '{operation}'. No user code was executed."])


class ConditionNode:
    async def execute(self, inputs: dict[str, Any], config: dict[str, Any], context: ExecutionContext) -> NodeResult:
        condition_input = inputs.get("input", context.supplied)
        passed = condition_passes(condition_input, config)
        branch = "true" if passed else "false"
        return NodeResult(
            {"value": passed, "branch": branch, "true": condition_input if passed else None, "false": condition_input if not passed else None},
            [f"Condition evaluated to {branch} using '{config.get('operator', 'eq')}'."],
        )


class LoopNode:
    async def execute(self, inputs: dict[str, Any], config: dict[str, Any], context: ExecutionContext) -> NodeResult:
        collection_template = config.get("collection", "{{nodes.input.value.items}}")
        collection = resolve(collection_template, context.outputs) if isinstance(collection_template, str) and collection_template.strip() else inputs.get("input")
        if not isinstance(collection, list):
            raise ValueError("Loop collection must resolve to a list.")
        limit = min(MAX_LOOP_ITERATIONS, int(config.get("max_iterations", 3)))
        selected = collection[:limit]
        item_template = config.get("item_template", "{{item}}")
        values, iterations = [], []
        for iteration, item in enumerate(selected):
            rendered = resolve(item_template, context.outputs, {"item": item, "index": iteration})
            values.append(rendered)
            iterations.append({"iteration": iteration + 1, "input": item, "output": rendered})
        stop_reason = "max_iterations" if len(collection) > limit else "collection_exhausted"
        return NodeResult(
            {"value": values, "items": values, "iteration_count": len(values), "stop_reason": stop_reason},
            iterations + [{"stop_reason": stop_reason}],
            {"collection": collection},
        )


class OutputNode:
    async def execute(self, inputs: dict[str, Any], config: dict[str, Any], context: ExecutionContext) -> NodeResult:
        value_template = config.get("value")
        value = resolve(value_template, context.outputs) if isinstance(value_template, str) and value_template.strip() else inputs.get("input")
        return NodeResult({"value": value}, ["Executed output node."])
