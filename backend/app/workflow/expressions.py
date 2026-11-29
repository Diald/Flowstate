from __future__ import annotations

import json
import re
from typing import Any

_TEMPLATE = re.compile(r"{{\s*([^{}]+)\s*}}")


def resolve(value: Any, outputs: dict[str, dict[str, Any]], extra: dict[str, Any] | None = None, strict: bool = False) -> Any:
    if isinstance(value, str):
        matches = list(_TEMPLATE.finditer(value))
        if len(matches) == 1 and matches[0].span() == (0, len(value)):
            result = _resolve_path(matches[0].group(1).strip(), outputs, extra)
            if strict and (result is None or isinstance(result, str) and not result.strip()):
                raise ValueError(f"Prompt reference '{{{{{matches[0].group(1).strip()}}}}}' has no value. Check the connected node ID and field name.")
            return result

        def replace(match: re.Match[str]) -> str:
            result = _resolve_path(match.group(1).strip(), outputs, extra)
            if result is None or isinstance(result, str) and not result.strip():
                if strict:
                    raise ValueError(f"Prompt reference '{{{{{match.group(1).strip()}}}}}' has no value. Check the connected node ID and field name.")
                return ""
            if isinstance(result, (dict, list)):
                return json.dumps(result, ensure_ascii=False)
            return str(result)
        return _TEMPLATE.sub(replace, value)
    if isinstance(value, dict):
        return {key: resolve(item, outputs, extra, strict) for key, item in value.items()}
    if isinstance(value, list):
        return [resolve(item, outputs, extra, strict) for item in value]
    return value


def _resolve_path(path: str, outputs: dict[str, dict[str, Any]], extra: dict[str, Any] | None) -> Any:
    parts = path.split(".")
    if parts[0] in (extra or {}):
        result: Any = (extra or {})[parts[0]]
        parts = parts[1:]
    elif len(parts) >= 3 and parts[0] == "nodes":
        result = outputs.get(parts[1], {})
        parts = parts[2:]
    else:
        return "{{" + path + "}}"
    for part in parts:
        if isinstance(result, dict):
            result = result.get(part)
        elif isinstance(result, list) and part.isdigit() and int(part) < len(result):
            result = result[int(part)]
        else:
            return None
    return result


def condition_passes(value: Any, config: dict[str, Any]) -> bool:
    operator = config.get("operator", "eq")
    expected = config.get("value", config.get("equals", True))
    path = config.get("path", "")
    if path:
        for segment in str(path).split("."):
            value = value.get(segment) if isinstance(value, dict) else None
    if operator == "exists":
        return value is not None
    if operator == "truthy":
        return bool(value)
    if operator == "falsy":
        return not bool(value)
    if operator == "eq":
        return value == expected
    if operator == "neq":
        return value != expected
    if operator in {"gt", "gte", "lt", "lte"}:
        try:
            left, right = float(value), float(expected)
        except (TypeError, ValueError):
            return False
        return {"gt": left > right, "gte": left >= right, "lt": left < right, "lte": left <= right}[operator]
    return False
