"""Signed identity assertion sent to each backend (ADR 005).

Header `X-Gateway-Assertion: base64url(payload).base64url(HMAC-SHA256(key, payload))`,
base64url without padding. `payload` is compact JSON with the fields in the
order v, iss, aud, sub, scopes, iat, exp, jti, method, name, so the bytes
match the test vector of the training backend (its ADR 0012). The HMAC is
computed over the exact payload bytes that are encoded.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import time
from collections.abc import Iterable

HEADER = "X-Gateway-Assertion"
REQUEST_ID_HEADER = "X-Request-Id"
VERSION = 1
ISSUER = "mcp-gateway"
LIFETIME_SECONDS = 60
# JSON-RPC methods whose assertion also carries the called name.
NAMED_METHODS = {"tools/call": "name", "prompts/get": "name", "resources/read": "uri"}
_BASE64URL = re.compile(r"^[A-Za-z0-9_-]+={0,2}$")


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def decode_key(value: str) -> bytes:
    """Decode a key given as base64url, padding optional (training ADR 0012)."""
    text = value.strip()
    if not _BASE64URL.match(text):
        raise ValueError("key is not base64url")
    body = text.rstrip("=")
    try:
        return base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))
    except ValueError:
        raise ValueError("key is not base64url") from None


def call_name(method: str, params: object) -> str | None:
    """The name an assertion binds for `method`: tool, prompt or resource URI."""
    field = NAMED_METHODS.get(method)
    if field is None or not isinstance(params, dict):
        return None
    value = params.get(field)
    return value if isinstance(value, str) else None


def sign(
    key: bytes,
    *,
    audience: str,
    subject: str,
    scopes: Iterable[str],
    method: str,
    name: str | None = None,
    now: int | None = None,
    lifetime: int = LIFETIME_SECONDS,
    jti: str | None = None,
) -> str:
    """A fresh assertion; `jti` is random unless given (tests only)."""
    if not 0 < lifetime <= LIFETIME_SECONDS:
        raise ValueError("assertion lifetime must be between 1 and 60 seconds")
    issued = int(time.time()) if now is None else now
    payload = {
        "v": VERSION,
        "iss": ISSUER,
        "aud": audience,
        "sub": subject,
        "scopes": sorted(set(scopes)),
        "iat": issued,
        "exp": issued + lifetime,
        "jti": jti or secrets.token_urlsafe(16),
        "method": method,
    }
    if name is not None:
        payload["name"] = name
    raw = json.dumps(payload, separators=(",", ":")).encode("ascii")
    signature = hmac.new(key, raw, hashlib.sha256).digest()
    return f"{b64url(raw)}.{b64url(signature)}"
