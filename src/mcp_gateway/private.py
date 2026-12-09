"""Static bearer for the private listener (`--private-no-auth`, ADR 006 amendment).

The private listener has no OAuth, but it is never unauthenticated: every
request except `GET /health` must carry `Authorization: Bearer <token>`, where
the token is `GATEWAY_PRIVATE_TOKEN` from the environment. A listener exposed
by mistake (a host network, a port on every address, a proxy route) then still
refuses callers without the token.
"""

from __future__ import annotations

import hmac

from starlette.types import ASGIApp, Receive, Scope, Send

PRIVATE_TOKEN_ENV = "GATEWAY_PRIVATE_TOKEN"
MIN_PRIVATE_TOKEN_CHARS = 32
OPEN_PATHS = ("/health",)


def load_private_token(environ) -> str:
    """The token, or ValueError naming the variable (never the value)."""
    token = (environ.get(PRIVATE_TOKEN_ENV) or "").strip()
    if len(token) < MIN_PRIVATE_TOKEN_CHARS:
        raise ValueError(f"{PRIVATE_TOKEN_ENV} must hold at least {MIN_PRIVATE_TOKEN_CHARS} characters")
    return token


class PrivateBearerMiddleware:
    def __init__(self, app: ASGIApp, token: str) -> None:
        self.app = app
        self._expected = f"Bearer {token}".encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("path") in OPEN_PATHS:
            await self.app(scope, receive, send)
            return
        presented = b""
        for name, value in scope.get("headers") or []:
            if name.lower() == b"authorization":
                presented = value
                break
        if not hmac.compare_digest(presented, self._expected):
            body = b'{"error":"unauthorized"}'
            await send({
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                    (b"www-authenticate", b"Bearer"),
                ],
            })
            await send({"type": "http.response.body", "body": body})
            return
        await self.app(scope, receive, send)
