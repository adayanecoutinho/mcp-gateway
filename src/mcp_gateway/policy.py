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

from .catalog import Catalog, Route
from .config import ClientConfig, GatewayConfig

PREAMBLE = (
    "This server is an MCP gateway in front of one or more backends. Tool and prompt "
    "names carry a backend prefix. Each section below comes from one backend and "
    "already uses the public names exposed here."
)
TRUNCATION_MARKER = "\n...[truncated by the gateway]"


@dataclass(frozen=True)
class ClientView:
    client: ClientConfig
    config: GatewayConfig
    catalog: Catalog

    @property
    def client_id(self) -> str:
        return self.client.client_id

    def _holds_any(self, required: tuple[str, ...]) -> bool:
        return bool(set(required) & self.client.scopes)

    def can_see_backend(self, backend: str) -> bool:
        """Resources, prompts and instructions: one scope of the backend default."""
        return self._holds_any(self.config.backends[backend].default_tool_scopes)

    def scopes_for(self, backend: str) -> list[str]:
        """Only the client's scopes that belong to this backend (sent in the assertion)."""
        return sorted(self.client.scopes & set(self.config.backends[backend].scopes))

    def tool(self, public: str) -> Route | None:
        entry = self.catalog.tools.get(public)
        if entry is None or public not in self.client.tools:
            return None
        route = entry[0]
        if not self._holds_any(self.config.backends[route.backend].scopes_for_tool(route.original)):
            return None
        return route

    def tools(self) -> list[types.Tool]:
        return [tool for public, (route, tool) in self.catalog.tools.items() if self.tool(public) is not None]

    def prompt(self, public: str) -> Route | None:
        entry = self.catalog.prompts.get(public)
        if entry is None or public not in self.client.prompts or not self.can_see_backend(entry[0].backend):
            return None
        return entry[0]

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
        """Gateway preamble plus one labelled section per visible backend, within the size limit."""
        parts = [PREAMBLE]
        for backend in self.config.backends:
            text = self.catalog.instructions.get(backend)
            if text and self.can_see_backend(backend):
                parts.append(f"## Backend: {backend}\n\n{text.strip()}")
        combined = "\n\n".join(parts)
        limit = self.config.instructions_limit
        if len(combined) > limit:
            combined = combined[: limit - len(TRUNCATION_MARKER)].rstrip() + TRUNCATION_MARKER
        return combined
