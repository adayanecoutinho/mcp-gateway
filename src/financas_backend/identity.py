"""Check of the gateway identity assertion on every request (ADR 005).

Same rules and order as the training backend's ADR 0012 and the fictional
backend in examples/: missing, bad signature, audience, lifetime, call,
replay, scope. The difference is the scope: here it depends on the call,
because write tools need `financas:write` (ADR 009).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

from mcp_gateway.assertion import ISSUER, VERSION, call_name, decode_key

MAX_LIFETIME = 60
MAX_SKEW = 30

__all__ = ["IdentityError", "ReplayCache", "call_name", "decode_key", "verify"]


class IdentityError(Exception):
    """Refusal with an HTTP status and a fixed code; never the request content."""

    def __init__(self, status: int, code: str):
        super().__init__(code)
        self.status = status
        self.code = code


class ReplayCache:
    """`jti` values seen inside their window, so one assertion is used once."""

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


def verify(header: str | None, keys: list[bytes], *, audience: str, method: str, name: str | None,
           required_scope: str, replay: ReplayCache, now: int | None = None,
           header_method: str | None = None, header_name: str | None = None) -> dict:
    """Return the claims, or raise IdentityError with a fixed code.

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
    if not isinstance(claims, dict) or claims.get("v") != VERSION or claims.get("iss") != ISSUER:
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
