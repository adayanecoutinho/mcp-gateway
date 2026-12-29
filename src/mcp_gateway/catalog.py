"""Routing catalog built once at start from the configuration and backend lists (ADR 004).

It maps public tool and prompt names to `(backend, original name)`, maps
resource URI schemes to backends, and keeps each backend's instructions and
descriptions with original names rewritten to public names.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from urllib.parse import urlsplit

import mcp_types as types

from .backend import BackendSnapshot
from .config import GatewayConfig
from .naming import rewrite_names


class CatalogError(Exception):
    """The backends and the configuration do not fit; the gateway must not start.

    `public` is the text that may be printed: without anything a backend sent.
    """

    def __init__(self, message: str, *, public: str | None = None):
        super().__init__(message)
        self.public = message if public is None else public


@dataclass(frozen=True)
class Route:
    public: str
    backend: str
    original: str


@dataclass
class Catalog:
    tools: dict[str, tuple[Route, types.Tool]] = field(default_factory=dict)
    prompts: dict[str, tuple[Route, types.Prompt]] = field(default_factory=dict)
    schemes: dict[str, str] = field(default_factory=dict)
    resources: dict[str, list[types.Resource]] = field(default_factory=dict)
    resource_templates: dict[str, list[types.ResourceTemplate]] = field(default_factory=dict)
    instructions: dict[str, str | None] = field(default_factory=dict)

    def backend_for_uri(self, uri: str) -> str | None:
        return self.schemes.get(uri_scheme(uri) or "")


def uri_scheme(uri: str) -> str | None:
    try:
        scheme = urlsplit(uri).scheme
    except ValueError:
        return None
    return scheme.lower() or None


def _rename_map(config: GatewayConfig, backend: str) -> dict[str, str]:
    names = dict(config.backends[backend].tools)
    names.update(config.backends[backend].prompts)
    return names


def build_catalog(config: GatewayConfig, snapshots: dict[str, BackendSnapshot]) -> Catalog:
    catalog = Catalog()
    for name, backend in config.backends.items():
        snapshot = snapshots[name]
        renames = _rename_map(config, name)

        offered_tools = {tool.name: tool for tool in snapshot.tools}
        missing = sorted(set(backend.tools) - set(offered_tools))
        if missing:
            raise CatalogError(f"backend '{name}' does not offer configured tools {missing}")
        for original, public in backend.tools.items():
            if public in catalog.tools:
                raise CatalogError(f"public tool name collision: '{public}'")
            tool = offered_tools[original].model_copy(
                update={"name": public, "description": rewrite_names(offered_tools[original].description, renames)}
            )
            catalog.tools[public] = (Route(public, name, original), tool)

        offered_prompts = {prompt.name: prompt for prompt in snapshot.prompts}
        missing = sorted(set(backend.prompts) - set(offered_prompts))
        if missing:
            raise CatalogError(f"backend '{name}' does not offer configured prompts {missing}")
        for original, public in backend.prompts.items():
            if public in catalog.prompts:
                raise CatalogError(f"public prompt name collision: '{public}'")
            prompt = offered_prompts[original].model_copy(
                update={"name": public, "description": rewrite_names(offered_prompts[original].description, renames)}
            )
            catalog.prompts[public] = (Route(public, name, original), prompt)

        schemes = {uri_scheme(r.uri) for r in snapshot.resources}
        schemes |= {uri_scheme(t.uri_template) for t in snapshot.resource_templates}
        if None in schemes:
            raise CatalogError(f"backend '{name}' offers a resource URI without a scheme")
        for scheme in sorted(s for s in schemes if s):
            owner = catalog.schemes.get(scheme)
            if owner is not None and owner != name:
                raise CatalogError(
                    f"resource URI scheme '{scheme}' is used by backends '{owner}' and '{name}'",
                    public=f"backends '{owner}' and '{name}' use the same resource URI scheme",
                )
            catalog.schemes[scheme] = name
        catalog.resources[name] = list(snapshot.resources)
        catalog.resource_templates[name] = list(snapshot.resource_templates)
        catalog.instructions[name] = rewrite_names(snapshot.instructions, renames)
    return catalog
