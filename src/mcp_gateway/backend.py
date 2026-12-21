"""MCP client for one backend: stateless, one HTTP request per call (ADR 001, 005).

Every HTTP request to the backend carries a fresh `X-Gateway-Assertion`
signed for the JSON-RPC method and name in that request's body, plus the
gateway request id. The client's own token never reaches the backend.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from typing import Any, TypeVar

import anyio
import httpx2
import mcp_types as types
from mcp.client.client import Client
from mcp.client.streamable_http import streamable_http_client
from mcp_types.version import MODERN_PROTOCOL_VERSIONS

from . import assertion
from .config import BackendConfig

MODERN_PROTOCOL = "2026-07-28"
GATEWAY_SUBJECT = "mcp-gateway"
MAX_LIST_PAGES = 50

T = TypeVar("T")


def call_mode(negotiated: str | None) -> str:
    """The client mode for calls after discovery negotiated `negotiated`.

    A modern version is pinned as is; a handshake-era version means the
    backend only speaks the initialize handshake, so calls use "legacy".
    Before any discovery the modern version is assumed.
    """
    if negotiated is None:
        return MODERN_PROTOCOL
    if negotiated in MODERN_PROTOCOL_VERSIONS:
        return negotiated
    return "legacy"


class BackendTimeout(Exception):
    """The backend did not answer within its timeout."""


class BackendFailure(Exception):
    """The backend answered with an error, or could not be reached."""


class AssertionAuth(httpx2.Auth):
    """Signs each outgoing request for the method and name in its JSON-RPC body."""

    requires_request_body = True

    def __init__(self, key: bytes, *, audience: str, subject: str, scopes: Iterable[str], request_id: str):
        self._key = key
        self._audience = audience
        self._subject = subject
        self._scopes = tuple(scopes)
        self._request_id = request_id

    def auth_flow(self, request: httpx2.Request):
        method, name = "", None
        try:
            message = json.loads(request.content or b"null")
        except ValueError:
            message = None
        if isinstance(message, dict) and isinstance(message.get("method"), str):
            method = message["method"]
            name = assertion.call_name(method, message.get("params"))
        if method:
            request.headers[assertion.HEADER] = assertion.sign(
                self._key,
                audience=self._audience,
                subject=self._subject,
                scopes=self._scopes,
                method=method,
                name=name,
            )
        request.headers[assertion.REQUEST_ID_HEADER] = self._request_id
        yield request


@dataclass
class BackendSnapshot:
    """What a backend offered when the gateway started."""

    instructions: str | None = None
    tools: list[types.Tool] = field(default_factory=list)
    resources: list[types.Resource] = field(default_factory=list)
    resource_templates: list[types.ResourceTemplate] = field(default_factory=list)
    prompts: list[types.Prompt] = field(default_factory=list)


class BackendClient:
    def __init__(self, config: BackendConfig, key: bytes):
        self.config = config
        self._key = key
        self.negotiated_version: str | None = None

    async def _with_client(
        self,
        op: Callable[[Client], Awaitable[T]],
        *,
        subject: str,
        scopes: Iterable[str],
        request_id: str,
        discover: bool = False,
    ) -> T:
        auth = AssertionAuth(
            self._key, audience=self.config.name, subject=subject, scopes=scopes, request_id=request_id
        )
        timeout = self.config.timeout_seconds
        try:
            with anyio.fail_after(timeout):
                async with httpx2.AsyncClient(auth=auth, timeout=httpx2.Timeout(timeout)) as http:
                    transport = streamable_http_client(self.config.url, http_client=http, terminate_on_close=False)
                    mode = "auto" if discover else call_mode(self.negotiated_version)
                    async with Client(transport, mode=mode, cache=None) as client:
                        return await op(client)
        except TimeoutError:
            raise BackendTimeout(self.config.name) from None
        except Exception as exc:  # noqa: BLE001 - any failure is a backend error to the caller
            # The exception text may echo request content; it is dropped here.
            raise BackendFailure(f"{self.config.name}: {type(exc).__name__}") from None

    async def discover(self, request_id: str) -> BackendSnapshot:
        """Read instructions and lists once, at gateway start."""
        scopes = self.config.discovery_scopes()

        async def op(client: Client) -> BackendSnapshot:
            self.negotiated_version = client.protocol_version
            snapshot = BackendSnapshot(instructions=client.instructions)
            caps = client.server_capabilities
            if caps.tools is not None:
                snapshot.tools = await _all_pages(client.list_tools, "tools")
            if caps.resources is not None:
                snapshot.resources = await _all_pages(client.list_resources, "resources")
                snapshot.resource_templates = await _all_pages(
                    client.list_resource_templates, "resource_templates"
                )
            if caps.prompts is not None:
                snapshot.prompts = await _all_pages(client.list_prompts, "prompts")
            return snapshot

        return await self._with_client(
            op, subject=GATEWAY_SUBJECT, scopes=scopes, request_id=request_id, discover=True
        )

    async def call_tool(self, name: str, arguments: dict[str, Any] | None, *, subject: str,
                        scopes: Iterable[str], request_id: str) -> types.CallToolResult:
        return await self._with_client(
            lambda client: client.call_tool(name, arguments),
            subject=subject, scopes=scopes, request_id=request_id,
        )

    async def read_resource(self, uri: str, *, subject: str, scopes: Iterable[str],
                            request_id: str) -> types.ReadResourceResult:
        return await self._with_client(
            lambda client: client.read_resource(uri, cache_mode="bypass"),
            subject=subject, scopes=scopes, request_id=request_id,
        )

    async def get_prompt(self, name: str, arguments: dict[str, str] | None, *, subject: str,
                         scopes: Iterable[str], request_id: str) -> types.GetPromptResult:
        return await self._with_client(
            lambda client: client.get_prompt(name, arguments),
            subject=subject, scopes=scopes, request_id=request_id,
        )


async def _all_pages(fetch: Callable[..., Awaitable[Any]], attribute: str) -> list:
    items: list = []
    cursor: str | None = None
    for _ in range(MAX_LIST_PAGES):
        page = await fetch(cursor=cursor, cache_mode="bypass")
        items.extend(getattr(page, attribute))
        cursor = page.next_cursor
        if not cursor:
            return items
    raise BackendFailure(f"more than {MAX_LIST_PAGES} pages of {attribute}")
