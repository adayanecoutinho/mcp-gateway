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
from mcp.shared.exceptions import MCPError
from mcp_types.version import MODERN_PROTOCOL_VERSIONS

from . import assertion, safe_logging
from .config import BackendConfig

MODERN_PROTOCOL = "2026-07-28"
GATEWAY_SUBJECT = "mcp-gateway"
MAX_LIST_PAGES = 50
# A whole discovery: the gateway asks often, and at start a port waits for it (ADR 011).
DISCOVERY_SECONDS = 10.0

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


class BackendError(Exception):
    """A call that failed. The attributes hold what may be logged or decided on, never a message."""

    by_gateway = False  # True when the gateway's own code raised the error behind it
    status: int | None = None  # HTTP status of the last request, if it was answered
    code: int | None = None  # JSON-RPC error code, when that is the only error
    cause = ""  # the types behind the error and, for a gateway error, its place in the code


class BackendTimeout(BackendError):
    """The backend did not answer within its timeout."""


class BackendFailure(BackendError):
    """The backend answered with an error, or could not be reached."""


class BackendRedirect(BackendFailure):
    """The backend answered a request with a redirect, which is never followed."""


class AssertionAuth(httpx2.Auth):
    """Signs each outgoing request for the method and name in its JSON-RPC body.

    `redirected` tells whether a JSON-RPC request got a 3xx answer. The SDK does
    not report it: some of those answers look like an error, others like a result.
    `status` is the HTTP status of the last such request, or None if it got no answer.
    An answer to a notification, or to the GET that resumes a stream, counts for neither.
    """

    requires_request_body = True

    def __init__(self, key: bytes, *, audience: str, subject: str, scopes: Iterable[str], request_id: str):
        self._key = key
        self._audience = audience
        self._subject = subject
        self._scopes = tuple(scopes)
        self._request_id = request_id
        self.redirected = False
        self.status: int | None = None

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
        if not method or "id" not in message:
            yield request
            return
        self.status = None
        response = yield request
        self.status = response.status_code
        if 300 <= response.status_code < 400:
            self.redirected = True


@dataclass
class BackendSnapshot:
    """What a backend offered in one complete discovery."""

    instructions: str | None = None
    tools: list[types.Tool] = field(default_factory=list)
    resources: list[types.Resource] = field(default_factory=list)
    resource_templates: list[types.ResourceTemplate] = field(default_factory=list)
    prompts: list[types.Prompt] = field(default_factory=list)
    version: str | None = None  # the protocol version it negotiated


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
        version: str | None = None,
        discover: bool = False,
    ) -> T:
        auth = AssertionAuth(
            self._key, audience=self.config.name, subject=subject, scopes=scopes, request_id=request_id
        )
        timeout = self.config.timeout_seconds
        if discover:
            timeout = min(timeout, DISCOVERY_SECONDS)
        error: Exception | None = None
        failure: BackendFailure | BackendTimeout
        with safe_logging.backend_call(self.config.name, request_id):
            try:
                with anyio.fail_after(timeout):
                    # The SDK follows a same-origin 307 or 308 by itself and sends the body
                    # again, so a write would run twice. `max_redirects` is the limit it obeys;
                    # `follow_redirects` is not.
                    async with httpx2.AsyncClient(
                        auth=auth, timeout=httpx2.Timeout(timeout), follow_redirects=False, max_redirects=0
                    ) as http:
                        transport = streamable_http_client(
                            self.config.url, http_client=http, terminate_on_close=False
                        )
                        mode = "auto" if discover else call_mode(version or self.negotiated_version)
                        async with Client(transport, mode=mode, cache=None) as client:
                            result = await op(client)
                if not auth.redirected:
                    return result
            except TimeoutError as exc:
                error, failure = exc, BackendTimeout(self.config.name)
            except Exception as exc:  # noqa: BLE001 - any failure is a backend error to the caller
                # The exception text may echo request content; it is dropped here.
                error, failure = exc, BackendFailure(f"{self.config.name}: {type(exc).__name__}")
            if auth.redirected:  # also when its body never ends and the time runs out
                failure = BackendRedirect(self.config.name)
            # The caller gets the same class either way: only the log and the start-up
            # message tell a gateway error from a backend failure.
            failure.status = auth.status
            try:
                failure.by_gateway = error is not None and safe_logging.raised_by_gateway(error)
                if error is not None:
                    failure.cause = safe_logging.error_types(error)
                    failure.code = safe_logging.only_code(error, MCPError)
                if failure.by_gateway:
                    failure.cause = safe_logging.cause(error)
            except Exception as exc:  # noqa: BLE001 - an error in this code is an error of the gateway
                error, failure.by_gateway, failure.cause = exc, True, safe_logging.UNCLASSIFIED
            if failure.by_gateway:
                safe_logging.attempt(safe_logging.unexpected_error, error, backend=self.config.name,
                                     request_id=request_id)
            if auth.redirected or not failure.by_gateway:
                cause = failure if isinstance(failure, (BackendRedirect, BackendTimeout)) else error
                safe_logging.attempt(safe_logging.backend_failed, self.config.name, request_id, cause, auth.status)
        raise failure

    async def discover(self, request_id: str) -> BackendSnapshot:
        """Read instructions and lists, at gateway start and from time to time after it."""
        scopes = self.config.discovery_scopes()

        async def op(client: Client) -> BackendSnapshot:
            snapshot = BackendSnapshot(instructions=client.instructions, version=client.protocol_version)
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

        snapshot = await self._with_client(
            op, subject=GATEWAY_SUBJECT, scopes=scopes, request_id=request_id, discover=True
        )
        # Only a complete discovery sets it: a backend that is starting can look like an older one.
        self.negotiated_version = snapshot.version
        return snapshot

    async def call_tool(self, name: str, arguments: dict[str, Any] | None, *, subject: str,
                        scopes: Iterable[str], request_id: str, version: str | None = None) -> types.CallToolResult:
        return await self._with_client(
            lambda client: client.call_tool(name, arguments),
            subject=subject, scopes=scopes, request_id=request_id, version=version,
        )

    async def read_resource(self, uri: str, *, subject: str, scopes: Iterable[str],
                            request_id: str, version: str | None = None) -> types.ReadResourceResult:
        return await self._with_client(
            lambda client: client.read_resource(uri, cache_mode="bypass"),
            subject=subject, scopes=scopes, request_id=request_id, version=version,
        )

    async def get_prompt(self, name: str, arguments: dict[str, str] | None, *, subject: str,
                         scopes: Iterable[str], request_id: str, version: str | None = None) -> types.GetPromptResult:
        return await self._with_client(
            lambda client: client.get_prompt(name, arguments),
            subject=subject, scopes=scopes, request_id=request_id, version=version,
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
