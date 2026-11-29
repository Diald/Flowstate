from __future__ import annotations

import http.client
import ipaddress
import os
import re
import socket
import ssl
from email.message import Message
from urllib.parse import SplitResult, parse_qsl, urlsplit

MAX_HTTP_RESPONSE_BYTES = 64_000
MAX_HTTP_TIMEOUT_SECONDS = 10.0
_ALLOWED_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE"}
_SENSITIVE_QUERY_KEY = re.compile(r"(?:auth|api[-_]?key|password|secret|token|credential|signature|(?:^|[-_])(?:sig|jwt)(?:$|[-_])|(?:^|[-_])key(?:$|[-_]))", re.IGNORECASE)


def validate_http_url_syntax(url: str) -> SplitResult:
    if not isinstance(url, str) or not url or len(url) > 2048:
        raise ValueError("HTTP URL must be a non-empty string up to 2,048 characters.")
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        port = parsed.port
    except ValueError as exc:
        raise ValueError("HTTP URL is invalid.") from exc
    if parsed.scheme.lower() not in {"http", "https"} or not host:
        raise ValueError("HTTP URL must use http or https and include a hostname.")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Credentials in HTTP URLs are not allowed; use a backend secret reference.")
    if parsed.fragment:
        raise ValueError("HTTP URLs must not include a fragment.")
    default_port = 443 if parsed.scheme.lower() == "https" else 80
    if port not in (None, default_port):
        raise ValueError("HTTP requests are restricted to the standard web ports 80 and 443.")
    if any(_SENSITIVE_QUERY_KEY.search(key) for key, _ in parse_qsl(parsed.query, keep_blank_values=True)):
        raise ValueError("Credentials and tokens must not be placed in HTTP URL query parameters.")
    return parsed


def _normalize_host(host: str) -> str:
    try:
        return host.encode("idna").decode("ascii").lower().rstrip(".")
    except UnicodeError as exc:
        raise ValueError("HTTP destination hostname is invalid.") from exc


def _allowed_hosts() -> set[str]:
    configured = os.getenv("HTTP_ALLOWED_HOSTS", "").strip()
    if not configured:
        return set()
    result = set()
    for host in configured.split(","):
        item = host.strip()
        if not item:
            continue
        result.add(_normalize_host(item))
    return result


def resolve_public_destination(url: str) -> tuple[SplitResult, str, int]:
    """Resolve once, reject non-public destinations, then pin the socket to a vetted IP."""
    parsed = validate_http_url_syntax(url)
    hostname = _normalize_host(parsed.hostname or "")
    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    allowed = _allowed_hosts()
    if allowed and hostname not in allowed:
        raise ValueError("HTTP destination is not in the configured host allowlist.")
    try:
        literal = ipaddress.ip_address(hostname)
    except ValueError:
        literal = None
    if literal is not None:
        addresses = [str(literal)]
    else:
        try:
            resolved = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
        except (OSError, socket.gaierror) as exc:
            raise ValueError("HTTP destination could not be resolved.") from exc
        addresses = list(dict.fromkeys(record[4][0] for record in resolved))
    if not addresses:
        raise ValueError("HTTP destination has no address records.")
    parsed_addresses: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    try:
        parsed_addresses = [ipaddress.ip_address(address.split("%", 1)[0]) for address in addresses]
    except ValueError as exc:
        raise ValueError("HTTP destination resolved to an invalid address.") from exc
    if any(not address.is_global for address in parsed_addresses):
        raise ValueError("HTTP destinations must resolve only to public IP addresses.")
    normalized_netloc = f"[{hostname}]" if ":" in hostname else hostname
    if parsed.port is not None:
        normalized_netloc += f":{parsed.port}"
    return parsed._replace(netloc=normalized_netloc), str(parsed_addresses[0]), port


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host: str, port: int, destination_ip: str, timeout: float) -> None:
        super().__init__(host, port, timeout=timeout)
        self.destination_ip = destination_ip

    def connect(self) -> None:
        self.sock = socket.create_connection((self.destination_ip, self.port), self.timeout, self.source_address)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, port: int, destination_ip: str, timeout: float) -> None:
        super().__init__(host, port, timeout=timeout, context=ssl.create_default_context())
        self.destination_ip = destination_ip

    def connect(self) -> None:
        raw_socket = socket.create_connection((self.destination_ip, self.port), self.timeout, self.source_address)
        try:
            self.sock = self._context.wrap_socket(raw_socket, server_hostname=self.host)
        except BaseException:
            raw_socket.close()
            raise


def perform_http_request(
    method: str,
    url: str,
    headers: dict[str, str],
    body: bytes | None,
    timeout_seconds: float,
) -> tuple[int, str, bytes]:
    method = method.upper()
    if method not in _ALLOWED_METHODS:
        raise ValueError("HTTP method is not supported.")
    parsed, destination_ip, port = resolve_public_destination(url)
    connection_type = _PinnedHTTPSConnection if parsed.scheme.lower() == "https" else _PinnedHTTPConnection
    normalized_host = parsed.hostname or ""
    connection = connection_type(normalized_host, port, destination_ip, min(MAX_HTTP_TIMEOUT_SECONDS, max(1.0, timeout_seconds)))
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query
    try:
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        payload = response.read(MAX_HTTP_RESPONSE_BYTES + 1)
        if len(payload) > MAX_HTTP_RESPONSE_BYTES:
            raise ValueError("HTTP response exceeded the 64 KB limit.")
        content_type = response.getheader("Content-Type", "")
        return response.status, content_type, payload
    except (TimeoutError, socket.timeout) as exc:
        raise RuntimeError("HTTP request timed out.") from exc
    except ValueError:
        raise
    except Exception as exc:
        raise RuntimeError("HTTP request failed. Check the destination, network policy, or timeout.") from exc
    finally:
        connection.close()


def safe_media_type(content_type: str) -> str:
    value = str(content_type).split(";", 1)[0].strip().lower()[:128]
    if not re.fullmatch(r"[a-z0-9!#$&^_.+-]+/[a-z0-9!#$&^_.+-]+", value):
        return ""
    return value


def decode_http_body(content_type: str, raw: bytes) -> object:
    message = Message()
    message["content-type"] = str(content_type)[:256]
    charset = message.get_content_charset() or "utf-8"
    try:
        text = raw.decode(charset, errors="replace")
    except LookupError:
        text = raw.decode("utf-8", errors="replace")
    normalized_type = safe_media_type(content_type)
    if normalized_type == "application/json" or normalized_type.endswith("+json"):
        import json
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass
    return text
