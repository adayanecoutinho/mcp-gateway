"""Verification of the gateway identity assertion, standard library only (ADR 005).

This is the check a backend runs on every internal HTTP request. It mirrors
what the training backend will run: constant-time signature check against
one or two keys (rotation), audience, lifetime with clock skew, method and
name bound to the JSON-RPC message, a replay cache and the backend scope.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

MAX_LIFETIME = 60
MAX_SKEW = 30
ISSUER = "mcp-gateway"
NAMED_METHODS = {"tools/call": "name", "prompts/get": "name", "resources/read": "uri"}
_ALPHABET = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")


class IdentityError(Exception):
    """Refusal with an HTTP status and a fixed code; never the request content."""

    def __init__(self, status: int, code: str):
        super().__init__(code)
        self.status = status
        self.code = code


class ReplayCache:
    def __init__(self) -> None:
        self._seen: dict[str, int] = {}

    def check_and_add(self, jti: str, expires: int, now: int) -> bool:
        self._seen = {k: v for k, v in self._seen.items() if v + MAX_SKEW >= now}
        if jti in self._seen:
            return False
        self._seen[jti] = expires
        return True


def _b64decode(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


def decode_key(value: str) -> bytes:
    """A key is base64url (padding optional) of at least 32 random bytes."""
    body = value.strip().rstrip("=")
    if not body or any(c not in _ALPHABET for c in body):
        raise ValueError("key is not base64url")
    return base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))


def call_name(method: str, params: object) -> str | None:
    field = NAMED_METHODS.get(method)
    if field is None or not isinstance(params, dict):
        return None
    value = params.get(field)
    return value if isinstance(value, str) else None


def verify(header: str | None, keys: list[bytes], *, audience: str, method: str, name: str | None,
           required_scope: str, replay: ReplayCache, now: int | None = None,
           header_method: str | None = None, header_name: str | None = None) -> dict:
    """Check order and codes as in the training backend's ADR 0012.

    `method`/`name` come from the JSON-RPC body; `header_method`/`header_name`
    from `Mcp-Method`/`Mcp-Name` when the request carries them.
    """
    if not header:
        raise IdentityError(401, "identity.missing")
    try:
        encoded_payload, encoded_signature = header.split(".")
        raw, signature = _b64decode(encoded_payload), _b64decode(encoded_signature)
    except ValueError:
        raise IdentityError(401, "identity.bad_signature") from None
    if not any(hmac.compare_digest(hmac.new(k, raw, hashlib.sha256).digest(), signature) for k in keys):
        raise IdentityError(401, "identity.bad_signature")
    try:
        claims = json.loads(raw)
    except ValueError:
        raise IdentityError(401, "identity.bad_signature") from None
    if not isinstance(claims, dict) or claims.get("v") != 1 or claims.get("iss") != ISSUER:
        raise IdentityError(401, "identity.bad_signature")
    if claims.get("aud") != audience:
        raise IdentityError(401, "identity.wrong_audience")
    current = int(time.time()) if now is None else now
    iat, exp = claims.get("iat"), claims.get("exp")
    if type(iat) is not int or type(exp) is not int or not 0 < exp - iat <= MAX_LIFETIME:
        raise IdentityError(401, "identity.expired")
    if current > exp + MAX_SKEW or iat > current + MAX_SKEW:
        raise IdentityError(401, "identity.expired")
    if claims.get("method") != method or claims.get("name") != name:
        raise IdentityError(401, "identity.wrong_call")
    if header_method is not None and header_method != method:
        raise IdentityError(401, "identity.wrong_call")
    if header_name is not None and header_name != name:
        raise IdentityError(401, "identity.wrong_call")
    jti = claims.get("jti")
    if not isinstance(jti, str) or not replay.check_and_add(jti, exp, current):
        raise IdentityError(401, "identity.replayed")
    scopes = claims.get("scopes")
    if not isinstance(scopes, list) or required_scope not in scopes:
        raise IdentityError(403, "identity.insufficient_scope")
    return claims
