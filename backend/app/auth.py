from __future__ import annotations

import hmac
import json
import os
import re
from typing import Mapping

from fastapi import Header, HTTPException

INVITES_ENV = "WORKFLOW_INVITE_TOKENS"
_USER_ID = re.compile(r"[A-Za-z0-9_.-]{1,64}\Z")
_MIN_TOKEN_LENGTH = 32


def load_invite_tokens() -> dict[str, str]:
    """Load invite-only beta credentials without ever logging token values."""
    raw = os.getenv(INVITES_ENV, "").strip()
    if not raw:
        return {}
    try:
        configured = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"{INVITES_ENV} must be a JSON object of user IDs to tokens.") from exc
    if not isinstance(configured, dict) or not configured:
        raise RuntimeError(f"{INVITES_ENV} must be a non-empty JSON object.")
    tokens: dict[str, str] = {}
    seen_tokens: set[str] = set()
    for user_id, token in configured.items():
        if not isinstance(user_id, str) or not _USER_ID.fullmatch(user_id):
            raise RuntimeError("Invite user IDs must be 1–64 letters, digits, dots, underscores, or hyphens.")
        if not isinstance(token, str) or len(token) < _MIN_TOKEN_LENGTH or not token.isascii() or token != token.strip():
            raise RuntimeError("Each invite token must contain at least 32 ASCII characters without surrounding whitespace.")
        if token in seen_tokens:
            raise RuntimeError("Each invite user must have a distinct token.")
        tokens[user_id] = token
        seen_tokens.add(token)
    return tokens


def authenticate(authorization: str | None = Header(default=None)) -> str:
    invites = load_invite_tokens()
    if not invites:
        # Local development runs bound to loopback only. Set invite tokens before
        # putting the API behind any shared or public network.
        return "local"
    scheme, separator, token = (authorization or "").partition(" ")
    # Invite values are ASCII by configuration. Filter malformed input before
    # compare_digest, which raises TypeError for non-ASCII strings.
    if separator and scheme.lower() == "bearer" and len(token) >= _MIN_TOKEN_LENGTH and token.isascii():
        for user_id, expected in invites.items():
            if hmac.compare_digest(token, expected):
                return user_id
    raise HTTPException(
        status_code=401,
        detail="A valid invite token is required.",
        headers={"WWW-Authenticate": "Bearer"},
    )
