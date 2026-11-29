from __future__ import annotations

import asyncio
import json
import os
import re
from typing import Any, Callable
from urllib.parse import urlencode, urlsplit, urlunsplit

from .context import ExecutionContext, NodeResult
from .http_client import MAX_HTTP_RESPONSE_BYTES, MAX_HTTP_TIMEOUT_SECONDS, decode_http_body, perform_http_request, safe_media_type, validate_http_url_syntax
from .expressions import resolve

SECRET_REFERENCE = re.compile(r"{{\s*secrets\.([A-Za-z_][A-Za-z0-9_]*)\s*}}\Z")
_HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+\Z")
_SENSITIVE_HEADERS = {"authorization", "proxy-authorization", "cookie", "set-cookie", "x-api-key"}
_PUBLIC_LITERAL_HEADERS = {"accept", "content-type", "user-agent", "if-match", "if-none-match", "if-modified-since", "if-unmodified-since", "range", "prefer", "x-request-id"}
_FORBIDDEN_HEADERS = {"host", "content-length", "transfer-encoding", "connection"}


def load_user_http_secrets(user_id: str) -> dict[str, str]:
    raw = os.getenv("HTTP_SECRET_VALUES", "").strip()
    if not raw:
        return {}
    try:
        configured = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError("HTTP_SECRET_VALUES must be a JSON map of user IDs to secret maps.") from exc
    if not isinstance(configured, dict):
        raise RuntimeError("HTTP_SECRET_VALUES must be a JSON map of user IDs to secret maps.")
    values = configured.get(user_id, {})
    if not isinstance(values, dict):
        raise RuntimeError("HTTP secret configuration for this user is invalid.")
    for name, value in values.items():
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) or not isinstance(value, str):
            raise RuntimeError("HTTP secret configuration for this user is invalid.")
    return values


def _redact(value: Any, secrets: list[str]) -> Any:
    if isinstance(value, str):
        for secret in secrets:
            if secret:
                value = value.replace(secret, "[REDACTED]")
        return value
    if isinstance(value, list):
        return [_redact(item, secrets) for item in value]
    if isinstance(value, dict):
        return {_redact(str(key), secrets): _redact(item, secrets) for key, item in value.items()}
    return value


def _safe_url_label(url: str) -> str:
    parsed = urlsplit(url)
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "[redacted]" if parsed.query else "", ""))


class HTTPNode:
    """Bounded HTTP node that only connects to vetted public addresses."""

    def __init__(self, requester: Callable[..., tuple[int, str, bytes]] = perform_http_request) -> None:
        self.requester = requester

    async def execute(self, inputs: dict[str, Any], config: dict[str, Any], context: ExecutionContext) -> NodeResult:
        method = str(config.get("method", "GET")).upper()
        url_template = config.get("url", "")
        if not isinstance(url_template, str):
            raise ValueError("HTTP URL must be a string.")
        resolved_url = resolve(url_template, context.outputs, strict=True)
        if not isinstance(resolved_url, str):
            raise ValueError("HTTP URL must resolve to a string.")
        query = config.get("query", {})
        if not isinstance(query, dict):
            raise ValueError("HTTP query parameters must be an object.")
        resolved_query = resolve(query, context.outputs, strict=True)
        if not isinstance(resolved_query, dict):
            raise ValueError("HTTP query parameters must resolve to an object.")
        if resolved_query:
            parsed = urlsplit(resolved_url)
            separator = "&" if parsed.query else ""
            query_suffix = urlencode(resolved_query, doseq=True)
            resolved_url = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, parsed.query + separator + query_suffix, ""))
        parsed = validate_http_url_syntax(resolved_url)

        headers_config = config.get("headers", {})
        if not isinstance(headers_config, dict):
            raise ValueError("HTTP headers must be an object.")
        user_secrets = load_user_http_secrets(context.user_id)
        used_secrets: list[str] = []
        headers: dict[str, str] = {}
        safe_header_summary: dict[str, str] = {}
        for name, raw_value in headers_config.items():
            if not isinstance(name, str) or not _HEADER_NAME.fullmatch(name) or name.lower() in _FORBIDDEN_HEADERS:
                raise ValueError("HTTP header name is invalid or reserved.")
            if not isinstance(raw_value, str):
                raise ValueError("HTTP header values must be strings.")
            secret_match = SECRET_REFERENCE.fullmatch(raw_value)
            if (name.lower() in _SENSITIVE_HEADERS or name.lower() not in _PUBLIC_LITERAL_HEADERS) and not secret_match:
                raise ValueError("Custom and sensitive HTTP headers must use a {{secrets.NAME}} reference.")
            if secret_match:
                secret_name = secret_match.group(1)
                if secret_name not in user_secrets:
                    raise ValueError(f"HTTP secret '{secret_name}' is not configured for this user.")
                value = user_secrets[secret_name]
                used_secrets.append(value)
                safe_header_summary[name] = "[REDACTED]"
            else:
                value = resolve(raw_value, context.outputs, strict=True)
                if not isinstance(value, str) or "\r" in value or "\n" in value:
                    raise ValueError("HTTP header value is invalid.")
                safe_header_summary[name] = value
            if "\r" in value or "\n" in value or len(value) > 8192:
                raise ValueError("HTTP header value is invalid.")
            headers[name] = value

        if used_secrets and parsed.scheme.lower() != "https":
            raise ValueError("HTTP secret references require an HTTPS URL.")

        body_value = resolve(config.get("body"), context.outputs, strict=True)
        body: bytes | None
        if body_value is None:
            body = None
        elif isinstance(body_value, str):
            body = body_value.encode("utf-8")
            headers.setdefault("Content-Type", "text/plain; charset=utf-8")
        else:
            body = json.dumps(body_value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            headers.setdefault("Content-Type", "application/json")
        if body and len(body) > MAX_HTTP_RESPONSE_BYTES:
            raise ValueError("HTTP request body exceeds the 64 KB limit.")
        if method == "GET" and body:
            raise ValueError("GET requests cannot include a body.")
        timeout = config.get("timeout_seconds", 10)
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout < 1 or timeout > MAX_HTTP_TIMEOUT_SECONDS:
            raise ValueError(f"HTTP timeout must be between 1 and {int(MAX_HTTP_TIMEOUT_SECONDS)} seconds.")

        try:
            status, content_type, raw_response = await asyncio.to_thread(
                self.requester, method, resolved_url, headers, body, float(timeout),
            )
        except ValueError:
            raise
        if not isinstance(raw_response, bytes) or len(raw_response) > MAX_HTTP_RESPONSE_BYTES:
            raise ValueError("HTTP response exceeded the 64 KB limit.")
        response_body = _redact(decode_http_body(content_type, raw_response), used_secrets)
        result = {"status": int(status), "ok": 200 <= int(status) < 300, "body": response_body}
        redirect_note = " Redirects are not followed." if 300 <= int(status) < 400 else ""
        media_type = safe_media_type(content_type) or "unknown content type"
        logs = [f"Received HTTP {int(status)} ({media_type}).{redirect_note}"]
        observed_inputs = {
            "method": method,
            "url": _safe_url_label(resolved_url),
            "headers": safe_header_summary,
            "body": body_value,
        }
        return NodeResult(result, logs, _redact(observed_inputs, used_secrets))
