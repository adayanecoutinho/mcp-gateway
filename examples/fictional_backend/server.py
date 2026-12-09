"""Fictional training backend for local development and tests.

It stands in for the training MCP server behind the gateway. Every value
here is invented. Run it with:

    EXAMPLE_BACKEND_KEY=<base64url of 32+ bytes> python examples/fictional_backend/server.py --port 8101

It serves Streamable HTTP, stateless with JSON responses, and refuses to
start without its assertion key. Every request must carry a valid
`X-Gateway-Assertion` for this backend, method and name (ADR 005).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from identity import IdentityError, ReplayCache, call_name, decode_key, verify  # noqa: E402
from mcp.server.mcpserver import MCPServer  # noqa: E402
from mcp.server.transport_security import TransportSecuritySettings  # noqa: E402

AUDIENCE = "training"
REQUIRED_SCOPE = "training:read"
KEY_ENV = "EXAMPLE_BACKEND_KEY"
PREVIOUS_KEY_ENV = "EXAMPLE_BACKEND_KEY_PREVIOUS"
MIN_KEY_BYTES = 32
MAX_BODY = 4 * 1024 * 1024

INSTRUCTIONS = (
    "Fictional training data. Before planning a session, call training_constraints first. "
    "For the next routine, use cycle_state. Use exercise_progression for one exercise and "
    "session_summary for recent sessions. Notes live under notes://methodology/."
)

log = logging.getLogger("fictional_backend")


def build_mcp() -> MCPServer:
    server = MCPServer(name="fictional-training", version="0.0.1", instructions=INSTRUCTIONS)

    @server.tool(description="Recent sessions, fictional. Call training_constraints before planning.")
    def session_summary(weeks: int = 4) -> str:
        return f"{weeks} weeks: 3 fictional sessions per week, 40 fictional sets each."

    @server.tool(description="Progression of one exercise, fictional. See cycle_state for the routine.")
    def exercise_progression(exercise: str) -> str:
        return f"Fictional progression for {exercise}: 10, 11, 12 fictional units."

    @server.tool(description="Operational restrictions, fictional. Also returns cycle_state.")
    def training_constraints() -> str:
        return "Fictional restriction: keep every fictional load at level 1. Cycle: routine A."

    @server.tool(description="Next routine and week, fictional.")
    def cycle_state() -> str:
        return "Next routine: A. Week 1. Fictional."

    @server.tool(description="Weekly cardio minutes, fictional.")
    def weekly_cardio() -> str:
        return "Fictional cardio: 90 minutes."

    @server.tool(description="Never configured in the gateway, so never exposed.")
    def internal_maintenance() -> str:
        return "should never be reachable through the gateway"

    @server.resource("notes://methodology/example-rules.md", mime_type="text/markdown",
                     description="Fictional methodology note.")
    def example_rules() -> str:
        return "# Fictional rules\n\nCall training_constraints first.\n"

    @server.prompt(description="Fictional weekly review prompt. Uses session_summary.")
    def weekly_review(focus: str) -> str:
        return f"Review the fictional week with focus on {focus}, using session_summary."

    return server


class AssertionMiddleware:
    """Checks the assertion against the JSON-RPC method and name before the SDK sees the request."""

    def __init__(self, app, keys: list[bytes]):
        self.app = app
        self.keys = keys
        self.replay = ReplayCache()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        request_id = headers.get("x-request-id", "-")[:64]
        if scope["method"] != "POST":
            await _refuse(send, 405, "method_not_allowed")
            return
        body, more = b"", True
        while more:
            message = await receive()
            body += message.get("body", b"")
            more = message.get("more_body", False)
            if len(body) > MAX_BODY:
                await _refuse(send, 413, "request_too_large")
                return
        try:
            rpc = json.loads(body)
        except ValueError:
            rpc = None
        method = rpc.get("method") if isinstance(rpc, dict) else None
        if not isinstance(method, str):
            await _refuse(send, 400, "invalid_request")
            return
        try:
            verify(headers.get("x-gateway-assertion"), self.keys, audience=AUDIENCE, method=method,
                   name=call_name(method, rpc.get("params")), required_scope=REQUIRED_SCOPE,
                   replay=self.replay, header_method=headers.get("mcp-method"),
                   header_name=headers.get("mcp-name"))
        except IdentityError as exc:
            # Fixed code and request id only: no method name, argument or assertion.
            log.warning("refused %s request_id=%s", exc.code, request_id)
            await _refuse(send, exc.status, exc.code)
            return

        sent = False

        async def replay_body():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await self.app(scope, replay_body, send)


async def _refuse(send, status: int, code: str) -> None:
    payload = json.dumps({"error": code}).encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"),
                            (b"content-length", str(len(payload)).encode())]})
    await send({"type": "http.response.body", "body": payload})


def load_keys() -> list[bytes]:
    keys = []
    for env in (KEY_ENV, PREVIOUS_KEY_ENV):
        value = os.environ.get(env, "")
        if value:
            try:
                key = decode_key(value)
            except ValueError:
                key = b""
            if len(key) < MIN_KEY_BYTES:
                raise SystemExit(f"fictional backend: {env} must hold base64url of at least {MIN_KEY_BYTES} bytes")
            keys.append(key)
    if not keys:
        raise SystemExit(f"fictional backend: refusing to start without {KEY_ENV}")
    return keys


def build_app(keys: list[bytes], host: str, port: int):
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[f"{host}:{port}"],
        allowed_origins=[],
    )
    app = build_mcp().streamable_http_app(stateless_http=True, json_response=True,
                                          transport_security=security, host=host)
    return AssertionMiddleware(app, keys)


def main() -> None:
    import uvicorn

    parser = argparse.ArgumentParser(description="Fictional training backend (HTTP, assertion required)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8101)
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    keys = load_keys()
    uvicorn.run(build_app(keys, args.host, args.port), host=args.host, port=args.port,
                log_level="warning", access_log=False, server_header=False)


if __name__ == "__main__":
    main()
