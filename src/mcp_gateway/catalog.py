"""Routing catalog built from the configuration and the backends' lists (ADR 004, ADR 011).

It maps public tool and prompt names to `(backend, original name)`, maps
resource URI schemes to backends, and keeps each backend's instructions and
descriptions with original names rewritten to public names. Routes and schemes
come from the configuration, so a backend that is down keeps them. A catalog
never changes: when a backend changes, a new one takes its place.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from urllib.parse import urlsplit

import mcp_types as types

from .backend import BackendSnapshot
from .config import GatewayConfig
from .naming import rewrite_names


class CatalogError(Exception):
    """What a backend offers does not fit the configuration, so nothing of it is used.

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


class State(Enum):
    ACTIVE = "active"
    DOWN = "down"  # answered before: the last lists stay, and calls still go to it
    UNSEEN = "not answering yet"  # never answered: only the notice tool, and nothing is sent
    ISOLATED = "isolated"  # set up wrongly: only the notice tool, and nothing is sent


@dataclass(frozen=True)
class Catalog:
    """Everything one request reads: what is listed, where it goes and the state of each backend."""

    tool_routes: Mapping[str, Route] = field(default_factory=dict)
    prompt_routes: Mapping[str, Route] = field(default_factory=dict)
    schemes: Mapping[str, str] = field(default_factory=dict)
    tools: Mapping[str, tuple[Route, types.Tool]] = field(default_factory=dict)
    prompts: Mapping[str, tuple[Route, types.Prompt]] = field(default_factory=dict)
    resources: Mapping[str, list[types.Resource]] = field(default_factory=dict)
    resource_templates: Mapping[str, list[types.ResourceTemplate]] = field(default_factory=dict)
    instructions: Mapping[str, str | None] = field(default_factory=dict)
    states: Mapping[str, State] = field(default_factory=dict)
    # Protocol version to call each backend with.
    versions: Mapping[str, str | None] = field(default_factory=dict)

    def backend_for_uri(self, uri: str) -> str | None:
        return self.schemes.get(uri_scheme(uri) or "")

    def takes_calls(self, backend: str) -> bool:
        return self.states[backend] in (State.ACTIVE, State.DOWN)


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


def check_snapshot(config: GatewayConfig, name: str, snapshot: BackendSnapshot) -> bool:
    """Refuse a backend whose lists do not fit the configuration.

    Returns whether it offers resources with a scheme that nobody declared;
    those are left out, and the rest of the backend is used.
    """
    backend = config.backends[name]
    offered = {tool.name: tool for tool in snapshot.tools}
    missing = sorted(set(backend.tools) - set(offered))
    if missing:
        raise CatalogError(f"backend '{name}' does not offer configured tools {missing}")
    if (offered[backend.notice_tool].input_schema or {}).get("required"):
        raise CatalogError(f"backend '{name}': the notice tool '{backend.notice_tool}' has a required argument")
    missing = sorted(set(backend.prompts) - {prompt.name for prompt in snapshot.prompts})
    if missing:
        raise CatalogError(f"backend '{name}' does not offer configured prompts {missing}")
    schemes = {uri_scheme(r.uri) for r in snapshot.resources}
    schemes |= {uri_scheme(t.uri_template) for t in snapshot.resource_templates}
    if None in schemes:
        raise CatalogError(f"backend '{name}' offers a resource URI without a scheme")
    for other in config.backends.values():
        shared = sorted(schemes & set(other.resource_schemes))
        if shared and other.name != name:
            raise CatalogError(
                f"backend '{name}' offers the resource URI scheme '{shared[0]}', which belongs to '{other.name}'",
                public=f"backend '{name}' offers a resource URI scheme that belongs to '{other.name}'",
            )
    return bool(schemes - set(backend.resource_schemes))


def _notice_tool(public: str, notice: str, offered: types.Tool | None) -> types.Tool:
    """The tool that stays listed while its backend is not active, with the notice first."""
    if offered is None:
        return types.Tool(name=public, description=notice, input_schema={"type": "object"},
                          annotations=types.ToolAnnotations(read_only_hint=True))
    description = "\n\n".join(text for text in (notice, offered.description) if text)
    return offered.model_copy(update={"description": description})


def build_catalog(config: GatewayConfig, snapshots: Mapping[str, BackendSnapshot],
                  states: Mapping[str, State] | None = None) -> Catalog:
    """The catalog for these backends. One without a snapshot has only its notice tool."""
    states = states or {name: State.ACTIVE if name in snapshots else State.UNSEEN for name in config.backends}
    catalog = Catalog(states=dict(states), versions={name: s.version for name, s in snapshots.items()})
    for name, backend in config.backends.items():
        for original, public in backend.tools.items():
            catalog.tool_routes[public] = Route(public, name, original)
        for original, public in backend.prompts.items():
            catalog.prompt_routes[public] = Route(public, name, original)
        catalog.schemes.update(dict.fromkeys(backend.resource_schemes, name))

        snapshot = snapshots.get(name)
        if snapshot is not None:
            check_snapshot(config, name, snapshot)
            renames = _rename_map(config, name)

            def renamed(item, public, renames=renames):
                return item.model_copy(update={"name": public, "description": rewrite_names(item.description, renames)})

            offered_tools = {tool.name: tool for tool in snapshot.tools}
            for original, public in backend.tools.items():
                catalog.tools[public] = (catalog.tool_routes[public], renamed(offered_tools[original], public))
            offered_prompts = {prompt.name: prompt for prompt in snapshot.prompts}
            for original, public in backend.prompts.items():
                catalog.prompts[public] = (catalog.prompt_routes[public], renamed(offered_prompts[original], public))
            declared = backend.resource_schemes
            catalog.resources[name] = [r for r in snapshot.resources if uri_scheme(r.uri) in declared]
            catalog.resource_templates[name] = [t for t in snapshot.resource_templates
                                                if uri_scheme(t.uri_template) in declared]
            catalog.instructions[name] = rewrite_names(snapshot.instructions, renames)
        if states[name] is not State.ACTIVE:
            public = backend.tools[backend.notice_tool]
            _, offered = catalog.tools.get(public, (None, None))
            catalog.tools[public] = (catalog.tool_routes[public], _notice_tool(public, backend.notice, offered))
    return catalog
