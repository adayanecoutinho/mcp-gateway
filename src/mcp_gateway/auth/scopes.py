"""The scope vocabulary of the authorization server, read from the gateway configuration (ADR 002).

Each backend declares its own scopes. The authorization server knows exactly
those, refuses any other at consent and on the command line, and refuses a
write scope without the read scope of the same area.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from ..config import GatewayConfig

ACCESS_LABELS = {"read": "read", "write": "write (needs read)"}


@dataclass(frozen=True)
class ScopeInfo:
    scope: str
    backend: str
    area: str | None
    access: str


def describe(scope: str, backend: str) -> ScopeInfo:
    """`training:read` -> area None, access read; `brain:health:write` -> area health, access write."""
    parts = scope.split(":")
    access = parts[-1] if len(parts) > 1 else scope
    area = ":".join(parts[1:-1]) or None
    return ScopeInfo(scope=scope, backend=backend, area=area, access=access)


class ScopeCatalog:
    def __init__(self, config: GatewayConfig) -> None:
        self._info: dict[str, ScopeInfo] = {}
        for backend in config.backends.values():
            for scope in backend.scopes:
                self._info[scope] = describe(scope, backend.name)

    @property
    def all(self) -> tuple[str, ...]:
        return tuple(self._info)

    def is_known(self, scope: str) -> bool:
        return scope in self._info

    def info(self, scope: str) -> ScopeInfo:
        return self._info[scope]

    def by_backend(self, scopes: Iterable[str]) -> dict[str, list[ScopeInfo]]:
        """Known scopes grouped by backend, in configuration order; reads before writes."""
        wanted = set(scopes)
        grouped: dict[str, list[ScopeInfo]] = {}
        for scope, info in self._info.items():
            if scope in wanted:
                grouped.setdefault(info.backend, []).append(info)
        for infos in grouped.values():
            infos.sort(key=lambda i: (i.area or "", i.access != "read"))
        return grouped

    def problem(self, scopes: Iterable[str]) -> str | None:
        """Why this set of scopes is not acceptable, or None."""
        values = list(scopes)
        if not values:
            return "at least one scope is required"
        unknown = sorted({s for s in values if not self.is_known(s)})
        if unknown:
            return f"unknown scope(s): {', '.join(unknown)}"
        orphans = write_without_read(values)
        if orphans:
            return f"write scope(s) need the matching read scope: {', '.join(orphans)}"
        return None


def write_without_read(scopes: Iterable[str]) -> list[str]:
    """Write scopes whose read scope (same prefix, `read` instead of `write`) is missing."""
    granted = set(scopes)
    return sorted(s for s in granted if s.endswith(":write") and s[: -len("write")] + "read" not in granted)
