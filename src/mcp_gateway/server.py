"""The MCP edge: an MCP server for the client, routing to backend clients (ADR 001).

Handlers resolve the caller to a `ClientView`, check it, route to the
backend that owns the public name, and write one audit line per request.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import mcp_types as types
from mcp.server.context import ServerRequestContext
from mcp.server.lowlevel import Server
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.exceptions import MCPError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from . import __version__, audit, safe_logging
from .backend import BackendClient, BackendError, BackendRedirect, BackendTimeout
from .policy import ClientView

ViewResolver = Callable[[ServerRequestContext[Any] | None], ClientView]
InstructionsSource = Callable[[], str | None]

# The answer when a tool that may write fails or times out: the gateway cannot tell
# whether the backend did it.
MSG_UNKNOWN_OUTCOME = "Não sei se a ação foi concluída. Confira antes de repetir."
# The answer for a backend that never answered or is set up wrongly: nothing goes to it.
MSG_NOTHING_SENT = "Serviço indisponível. Nada foi enviado."


class GatewayServer(Server):
    """Low-level server whose instructions may depend on the current request's token.

    The SDK reads `instructions` when it answers `initialize` or
    `server/discover`, inside the request, so a per-token view can supply them.
    """

    _instructions_source: InstructionsSource | None = None
    _static_instructions: str | None = None

    @property
    def instructions(self) -> str | None:  # type: ignore[override]
        if self._instructions_source is not None:
            return self._instructions_source()
        return self._static_instructions

    @instructions.setter
    def instructions(self, value: str | None) -> None:
        self._static_instructions = value


def _request_id() -> str:
    return uuid.uuid4().hex


def _may_write(tool: types.Tool) -> bool:
    """Every tool may write unless its backend declares it read-only."""
    return tool.annotations is None or tool.annotations.read_only_hint is not True


def _answered_no(exc: Exception) -> bool:
    """Whether the backend itself refused the request, which proves that it is up."""
    return (isinstance(exc, BackendError) and exc.code == types.INVALID_PARAMS and not exc.by_gateway
            and not isinstance(exc, (BackendRedirect, BackendTimeout)))


def _elapsed_ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


def build_server(resolve_view: ViewResolver, backends: dict[str, BackendClient],
                 instructions: str | InstructionsSource, lifespan: Callable[[Any], Any] | None = None) -> Server:
    """Build the low-level SDK server whose handlers enforce the client view.

    `resolve_view` raises PermissionError when the request has no usable
    identity; the request then fails without reaching any backend. `lifespan`
    runs once, for as long as the HTTP application.
    """

    def view_of(ctx) -> ClientView:
        try:
            return resolve_view(ctx)
        except PermissionError:
            raise MCPError(code=types.INVALID_REQUEST, message="Not authorized") from None

    def audit_list(view: ClientView, method: str, started: float, request_id: str) -> None:
        audit.record(event="mcp.list", client_id=view.client_id, backend=None, method=method, tool=None,
                     outcome="ok", duration_ms=_elapsed_ms(started), request_id=request_id)

    async def forward(view: ClientView, *, backend: str, method: str, tool: str | None,
                      call: Callable[[str], Awaitable[Any]], started: float, may_write: bool = False) -> Any:
        """Call the backend; a failure answers with the request id, the backend's name and its notice.

        The notice is a fixed text of the configuration (ADR 011). It is left
        out only when the backend itself refused the request as invalid. A
        backend that takes no calls gets nothing, and the answer says so.

        For `tools/call` the failure is a `CallToolResult` with `isError` set,
        as the MCP specification asks, so the model sees it and can recover.
        Other methods fail with a JSON-RPC internal error. A result the
        backend itself marked `isError` is returned unchanged.

        With `may_write` the failure says the outcome is unknown, even when the
        request never reached the backend: the two cases look the same here.
        The call is never repeated.
        """
        request_id = _request_id()
        outcome, sent, notice = "ok", view.catalog.takes_calls(backend), True
        try:
            if sent:
                return await call(request_id)
            outcome = "backend_error"
            message = f"{MSG_NOTHING_SENT} (request {request_id})"
        except BackendTimeout:
            outcome = "timeout"
            message = f"Backend timeout (request {request_id})"
        except Exception as exc:  # noqa: BLE001 - the detail stays out of the answer and the log
            outcome = "backend_error"
            message = f"Backend error (request {request_id})"
            notice = not _answered_no(exc)
            if not isinstance(exc, BackendError):  # the backend client has logged those
                safe_logging.attempt(safe_logging.unexpected_error, exc, backend=backend, request_id=request_id)
        finally:
            audit.record(event="mcp.call", client_id=view.client_id, backend=backend, method=method, tool=tool,
                         outcome=outcome, duration_ms=_elapsed_ms(started), request_id=request_id)
        if may_write and sent:
            message = f"{MSG_UNKNOWN_OUTCOME} (request {request_id})"
        detail = f"Backend: {backend}" + (f"\n\n{view.config.backends[backend].notice}" if notice else "")
        if method == "tools/call":
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=text) for text in (message, detail)], is_error=True)
        raise MCPError(code=types.INTERNAL_ERROR, message=f"{message}\n\n{detail}")

    def deny(view: ClientView, *, method: str, backend: str | None, tool: str | None, started: float) -> None:
        audit.record(event="mcp.call", client_id=view.client_id, backend=backend, method=method, tool=tool,
                     outcome="denied", duration_ms=_elapsed_ms(started), request_id=_request_id())

    async def list_tools(ctx, params) -> types.ListToolsResult:
        started, view = time.monotonic(), view_of(ctx)
        result = types.ListToolsResult(tools=view.tools())
        audit_list(view, "tools/list", started, _request_id())
        return result

    async def call_tool(ctx, params: types.CallToolRequestParams) -> types.CallToolResult:
        started, view = time.monotonic(), view_of(ctx)
        route = view.tool(params.name)
        if route is None:
            # Same answer whether the tool is off the allowlist or does not exist (ADR 002).
            known = view.catalog.tool_routes.get(params.name)
            deny(view, method="tools/call", backend=known.backend if known else None,
                 tool=params.name if known else None, started=started)
            raise MCPError(code=types.INVALID_PARAMS, message=f"Unknown tool: {params.name}")
        client, version = backends[route.backend], view.catalog.versions.get(route.backend)
        _, listed = view.catalog.tools.get(route.public, (None, None))
        return await forward(
            view, backend=route.backend, method="tools/call", tool=route.public, started=started,
            may_write=listed is None or _may_write(listed),
            call=lambda rid: client.call_tool(route.original, params.arguments, subject=view.client_id,
                                              scopes=view.scopes_for(route.backend), request_id=rid,
                                              version=version),
        )

    async def list_prompts(ctx, params) -> types.ListPromptsResult:
        started, view = time.monotonic(), view_of(ctx)
        result = types.ListPromptsResult(prompts=view.prompts())
        audit_list(view, "prompts/list", started, _request_id())
        return result

    async def get_prompt(ctx, params: types.GetPromptRequestParams) -> types.GetPromptResult:
        started, view = time.monotonic(), view_of(ctx)
        route = view.prompt(params.name)
        if route is None:
            known = view.catalog.prompt_routes.get(params.name)
            deny(view, method="prompts/get", backend=known.backend if known else None, tool=None,
                 started=started)
            raise MCPError(code=types.INVALID_PARAMS, message=f"Unknown prompt: {params.name}")
        client, version = backends[route.backend], view.catalog.versions.get(route.backend)
        return await forward(
            view, backend=route.backend, method="prompts/get", tool=None, started=started,
            call=lambda rid: client.get_prompt(route.original, params.arguments, subject=view.client_id,
                                               scopes=view.scopes_for(route.backend), request_id=rid,
                                               version=version),
        )

    async def list_resources(ctx, params) -> types.ListResourcesResult:
        started, view = time.monotonic(), view_of(ctx)
        result = types.ListResourcesResult(resources=view.resources())
        audit_list(view, "resources/list", started, _request_id())
        return result

    async def list_resource_templates(ctx, params) -> types.ListResourceTemplatesResult:
        started, view = time.monotonic(), view_of(ctx)
        result = types.ListResourceTemplatesResult(resource_templates=view.resource_templates())
        audit_list(view, "resources/templates/list", started, _request_id())
        return result

    async def read_resource(ctx, params: types.ReadResourceRequestParams) -> types.ReadResourceResult:
        started, view = time.monotonic(), view_of(ctx)
        uri = str(params.uri)
        backend = view.resource_backend(uri)
        if backend is None:
            deny(view, method="resources/read", backend=None, tool=None, started=started)
            raise MCPError(code=types.INVALID_PARAMS, message="Resource not found")
        client, version = backends[backend], view.catalog.versions.get(backend)
        return await forward(
            view, backend=backend, method="resources/read", tool=None, started=started,
            call=lambda rid: client.read_resource(uri, subject=view.client_id,
                                                  scopes=view.scopes_for(backend), request_id=rid, version=version),
        )

    server = GatewayServer(
        "mcp-gateway",
        version=__version__,
        instructions=instructions if isinstance(instructions, str) else None,
        on_list_tools=list_tools,
        on_call_tool=call_tool,
        on_list_prompts=list_prompts,
        on_get_prompt=get_prompt,
        on_list_resources=list_resources,
        on_list_resource_templates=list_resource_templates,
        on_read_resource=read_resource,
        **({"lifespan": lifespan} if lifespan else {}),
    )
    if not isinstance(instructions, str):
        server._instructions_source = instructions
    return server


async def health(_: Request) -> JSONResponse:
    """The process answers. A backend that is down does not change it: see `services.Services.health`."""
    return JSONResponse({"status": "ok"})


def build_app(server: Server, *, host: str, port: int, allowed_hosts: list[str] | None = None,
              allowed_origins: list[str] | None = None, auth_kwargs: dict | None = None,
              extra_routes: list[Route] | None = None) -> Starlette:
    """Streamable HTTP at /mcp (stateless, JSON responses) and /health.

    DNS rebinding protection stays on: only the listed Host and Origin values
    reach /mcp. In OAuth mode, `auth_kwargs` protects /mcp with bearer tokens
    and adds the authorization server endpoints and metadata.
    """
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[f"{host}:{port}", f"127.0.0.1:{port}", f"localhost:{port}", *(allowed_hosts or [])],
        allowed_origins=[f"http://{host}:{port}", f"http://127.0.0.1:{port}", f"http://localhost:{port}",
                         *(allowed_origins or [])],
    )
    return server.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        json_response=True,
        transport_security=security,
        host=host,
        custom_starlette_routes=[Route("/health", health, methods=["GET"]), *(extra_routes or [])],
        **(auth_kwargs or {}),
    )
