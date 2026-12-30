"""What one client may see and call (ADR 002, ADR 007).

A tool call is allowed when the client's effective scopes include at least
one scope from that tool's any-of list. A tool with no list uses the backend
default (`tool_scope` alone is that default as one scope). Resources, prompts
and instructions use the default list. A name that is not allowed is answered
exactly like a name that does not exist. There is no write-to-read expansion:
a write scope satisfies a list only when the list names it.
"""

from __future__ import annotations

from dataclasses import dataclass

import mcp_types as types

from .catalog import Catalog, Route, State
from .config import ClientConfig, GatewayConfig

PREAMBLE = (
    "This server is an MCP gateway in front of one or more backends. Tool and prompt "
    "names carry a backend prefix. Each section below comes from one backend and "
    "already uses the public names exposed here."
)
TRUNCATION_MARKER = "\n...[truncated by the gateway]"


def _section(backend: str, text: str) -> str:
    return f"## Backend: {backend}\n\n{text.strip()}"


def notices_length(config: GatewayConfig) -> int:
    """The size of the instructions when every backend is down, with room for the truncation marker."""
    parts = [PREAMBLE, *(_section(backend.name, backend.notice) for backend in config.backends.values())]
    return len("\n\n".join(parts)) + len(TRUNCATION_MARKER)


@dataclass(frozen=True)
class ClientView:
    """One client and one catalog, fixed for the whole request.

    Permissions come from the configuration only, so they are the same whether
    a backend is up, down or was never seen (ADR 011).
    """

    client: ClientConfig
    config: GatewayConfig
    catalog: Catalog

    @property
    def client_id(self) -> str:
        return self.client.client_id

    def can_see_backend(self, backend: str) -> bool:
        """Resources, prompts and instructions: one scope of the backend default."""
        return self.client.may_use_default(self.config.backends[backend])

    def scopes_for(self, backend: str) -> list[str]:
        """Only the client's scopes that belong to this backend (sent in the assertion)."""
        return sorted(self.client.scopes & set(self.config.backends[backend].scopes))

    def tool(self, public: str) -> Route | None:
        route = self.catalog.tool_routes.get(public)
        if route is None or not self.client.may_use_tool(self.config.backends[route.backend], route.original):
            return None
        return route

    def tools(self) -> list[types.Tool]:
        return [tool for public, (route, tool) in self.catalog.tools.items() if self.tool(public) is not None]

    def prompt(self, public: str) -> Route | None:
        route = self.catalog.prompt_routes.get(public)
        if route is None or not self.client.may_use_prompt(self.config.backends[route.backend], route.original):
            return None
        return route

    def prompts(self) -> list[types.Prompt]:
        return [prompt for public, (route, prompt) in self.catalog.prompts.items() if self.prompt(public) is not None]

    def resource_backend(self, uri: str) -> str | None:
        backend = self.catalog.backend_for_uri(uri)
        if backend is None or not self.can_see_backend(backend):
            return None
        return backend

    def resources(self) -> list[types.Resource]:
        return [r for b, items in self.catalog.resources.items() if self.can_see_backend(b) for r in items]

    def resource_templates(self) -> list[types.ResourceTemplate]:
        return [t for b, items in self.catalog.resource_templates.items() if self.can_see_backend(b) for t in items]

    def instructions(self) -> str:
        """Gateway preamble, notices, then one labelled section per visible backend, within the size limit.

        A backend that is not active has its notice in place of its section, which
        could hold data that looks current. Notices come first, so the limit never
        cuts them, in the order of the configuration.
        """
        notices, sections = [], []
        for name, backend in self.config.backends.items():
            if self.catalog.states[name] is not State.ACTIVE:
                if self.client.reaches(backend):
                    notices.append(_section(name, backend.notice))
                continue
            text = self.catalog.instructions.get(name)
            if text and self.can_see_backend(name):
                sections.append(_section(name, text))
        combined = "\n\n".join([PREAMBLE, *notices, *sections])
        limit = self.config.instructions_limit
        if len(combined) > limit:
            combined = combined[: limit - len(TRUNCATION_MARKER)].rstrip() + TRUNCATION_MARKER
        return combined
