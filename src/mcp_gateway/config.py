"""Gateway configuration: backends, their exposed tools, and pre-registered clients.

The file is TOML (see `gateway.example.toml`). It holds no secret: each backend
names the environment variable that carries its assertion key (ADR 005).

Each tool is allowed by an any-of list of that backend's scopes (ADR 007).
`tool_scope` is the legacy form: one scope for every tool. `default_tool_scopes`
is that list for tools not named under `tool_scopes`. Keys there are original
backend tool names, the same strings as `tools`, not public names.

Each backend also declares its resource URI schemes and what the gateway shows
while the backend is down: a notice, and the read tool that stays listed
(ADR 011). The file is checked in full before any backend is contacted.
"""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .assertion import decode_key
from .naming import default_public_name, find_collisions, validate_public_name

DEFAULT_INSTRUCTIONS_LIMIT = 8000
DEFAULT_BACKEND_TIMEOUT_SECONDS = 60.0
MIN_KEY_BYTES = 32
_URI_SCHEME = re.compile(r"[a-z][a-z0-9+.-]*")


class ConfigError(Exception):
    """The configuration is invalid; the gateway must not start."""


@dataclass(frozen=True)
class BackendConfig:
    name: str
    url: str
    prefix: str
    key_env: str
    scopes: tuple[str, ...]
    # Any-of list used when a tool has no entry in `tool_scopes` (ADR 007).
    default_tool_scopes: tuple[str, ...]
    # Original backend tool name -> public name (ADR 004).
    tools: dict[str, str]
    # URI schemes of its resources. A resource with another scheme is left out (ADR 011).
    resource_schemes: tuple[str, ...]
    # While the backend is down: the tool that stays listed (original name) and the text shown.
    notice_tool: str
    notice: str
    # Set when the file used the legacy single `tool_scope`; otherwise None.
    tool_scope: str | None = None
    # Original backend tool name -> any-of scopes. Absent tools use the default.
    tool_scopes: dict[str, tuple[str, ...]] = field(default_factory=dict)
    # Original backend prompt name -> public name.
    prompts: dict[str, str] = field(default_factory=dict)
    timeout_seconds: float = DEFAULT_BACKEND_TIMEOUT_SECONDS

    def scopes_for_tool(self, original: str) -> tuple[str, ...]:
        """Any-of scopes that allow this original tool name."""
        return self.tool_scopes.get(original, self.default_tool_scopes)

    def discovery_scopes(self) -> list[str]:
        """Scopes for the gateway's own startup lists.

        The legacy `tool_scope` is the whole list. Per-tool entries are included
        so a tool gated by a scope outside the default is still returned at start.
        """
        names = set(self.default_tool_scopes)
        for required in self.tool_scopes.values():
            names.update(required)
        return sorted(names)


@dataclass(frozen=True)
class ClientConfig:
    client_id: str
    scopes: frozenset[str]
    tools: frozenset[str]
    prompts: frozenset[str] = frozenset()

    def _holds_any(self, required: tuple[str, ...]) -> bool:
        return bool(set(required) & self.scopes)

    def may_use_tool(self, backend: BackendConfig, original: str) -> bool:
        return backend.tools[original] in self.tools and self._holds_any(backend.scopes_for_tool(original))

    def may_use_default(self, backend: BackendConfig) -> bool:
        """Resources, prompts and instructions: one scope of the backend default."""
        return self._holds_any(backend.default_tool_scopes)

    def may_use_prompt(self, backend: BackendConfig, original: str) -> bool:
        return backend.prompts[original] in self.prompts and self.may_use_default(backend)

    def reaches(self, backend: BackendConfig) -> bool:
        """Whether the client can use anything of this backend: a tool, a prompt or its resources."""
        return (any(self.may_use_tool(backend, name) for name in backend.tools)
                or any(self.may_use_prompt(backend, name) for name in backend.prompts)
                or (bool(backend.resource_schemes) and self.may_use_default(backend)))


@dataclass(frozen=True)
class GatewayConfig:
    backends: dict[str, BackendConfig]
    clients: dict[str, ClientConfig]
    instructions_limit: int = DEFAULT_INSTRUCTIONS_LIMIT

    def backend_for_scope(self, scope: str) -> BackendConfig | None:
        for backend in self.backends.values():
            if scope in backend.scopes:
                return backend
        return None


def _str(table: dict, key: str, where: str) -> str:
    value = table.get(key)
    if not isinstance(value, str) or not value:
        raise ConfigError(f"{where}: '{key}' must be a non-empty string")
    return value


def _str_list(table: dict, key: str, where: str, *, required: bool = True) -> list[str]:
    value = table.get(key, None if required else [])
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise ConfigError(f"{where}: '{key}' must be a list of non-empty strings")
    if len(set(value)) != len(value):
        raise ConfigError(f"{where}: '{key}' has duplicates")
    return value


def _name_map(table: dict, list_key: str, overrides_key: str, prefix: str, where: str) -> dict[str, str]:
    originals = _str_list(table, list_key, where, required=list_key == "tools")
    overrides = table.get(overrides_key, {})
    if not isinstance(overrides, dict):
        raise ConfigError(f"{where}: '{overrides_key}' must be a table")
    unknown = set(overrides) - set(originals)
    if unknown:
        raise ConfigError(f"{where}: '{overrides_key}' names entries not in '{list_key}': {sorted(unknown)}")
    mapping: dict[str, str] = {}
    for original in originals:
        public = overrides.get(original) or default_public_name(prefix, original)
        try:
            validate_public_name(public)
        except ValueError as exc:
            raise ConfigError(f"{where}: {exc}") from None
        mapping[original] = public
    return mapping


def _scope_list(value: object, scopes: list[str], where: str, label: str) -> tuple[str, ...]:
    """A non-empty any-of list, every entry one of this backend's scopes."""
    if not isinstance(value, list) or not value or not all(isinstance(item, str) and item for item in value):
        raise ConfigError(f"{where}: '{label}' must be a non-empty list of scopes")
    if len(set(value)) != len(value):
        raise ConfigError(f"{where}: '{label}' has duplicates")
    outside = [item for item in value if item not in scopes]
    if outside:
        raise ConfigError(f"{where}: '{label}' has scopes outside this backend: {outside}")
    return tuple(value)


def _tool_policy(
    table: dict, scopes: list[str], tools: dict[str, str], where: str
) -> tuple[str | None, tuple[str, ...], dict[str, tuple[str, ...]]]:
    """Legacy `tool_scope`, or `default_tool_scopes`, plus optional per-tool lists.

    The two default forms cannot be combined: a single string already means
    "this one scope for every tool that is not listed".
    """
    has_single = "tool_scope" in table
    has_default = "default_tool_scopes" in table
    if has_single and has_default:
        raise ConfigError(f"{where}: set 'tool_scope' or 'default_tool_scopes', not both")
    if not has_single and not has_default:
        raise ConfigError(f"{where}: 'tool_scope' or 'default_tool_scopes' is required")
    legacy: str | None = None
    if has_single:
        legacy = _str(table, "tool_scope", where)
        if legacy not in scopes:
            raise ConfigError(f"{where}: 'tool_scope' must be one of its 'scopes'")
        default = (legacy,)
    else:
        default = _scope_list(table.get("default_tool_scopes"), scopes, where, "default_tool_scopes")
    raw = table.get("tool_scopes", {})
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: 'tool_scopes' must be a table")
    per_tool: dict[str, tuple[str, ...]] = {}
    for name, value in raw.items():
        if name not in tools:
            raise ConfigError(f"{where}: 'tool_scopes' names '{name}', which is not in 'tools'")
        per_tool[name] = _scope_list(value, scopes, where, f"tool_scopes.{name}")
    return legacy, default, per_tool


def _resource_schemes(table: dict, where: str) -> tuple[str, ...]:
    if "resource_schemes" not in table:
        raise ConfigError(f"{where}: 'resource_schemes' is required: the URI schemes of its resources, or [] "
                          "when it has none")
    schemes = [scheme.lower() for scheme in _str_list(table, "resource_schemes", where)]
    if len(set(schemes)) != len(schemes):
        raise ConfigError(f"{where}: 'resource_schemes' has duplicates")
    for scheme in schemes:
        if not _URI_SCHEME.fullmatch(scheme):
            raise ConfigError(f"{where}: 'resource_schemes' takes a scheme without '://', not '{scheme}'")
    return tuple(schemes)


def _notice(name: str, table: dict, tools: dict[str, str], default: tuple[str, ...],
            per_tool: dict[str, tuple[str, ...]], where: str) -> tuple[str, str]:
    """The read tool that stays listed while the backend is down, and the text shown."""
    where = f"{where}.unavailable"
    notice = table.get("unavailable")
    if not isinstance(notice, dict):
        raise ConfigError(f"[{where}] is required, with 'tool' and 'notice': what clients see while '{name}' is down")
    tool = _str(notice, "tool", where)
    if tool not in tools:
        raise ConfigError(f"{where}: 'tool' names '{tool}', which is not in 'tools'")
    if any(scope.endswith(":write") for scope in per_tool.get(tool, default)):
        raise ConfigError(f"{where}: 'tool' must be a read tool, and '{tool}' accepts a write scope")
    text = _str(notice, "notice", where).strip()
    if not text:
        raise ConfigError(f"{where}: 'notice' must not be blank")
    return tool, text


def _backend(name: str, table: dict) -> BackendConfig:
    where = f"backends.{name}"
    if not isinstance(table, dict):
        raise ConfigError(f"{where} must be a table")
    prefix = _str(table, "prefix", where)
    scopes = _str_list(table, "scopes", where)
    tools = _name_map(table, "tools", "public_names", prefix, where)
    legacy, default, per_tool = _tool_policy(table, scopes, tools, where)
    notice_tool, notice = _notice(name, table, tools, default, per_tool, where)
    timeout = table.get("timeout_seconds", DEFAULT_BACKEND_TIMEOUT_SECONDS)
    if not isinstance(timeout, (int, float)) or not 0 < timeout <= 200:
        raise ConfigError(f"{where}: 'timeout_seconds' must be a number in (0, 200]")
    return BackendConfig(
        name=name,
        url=_str(table, "url", where),
        prefix=prefix,
        key_env=_str(table, "key_env", where),
        scopes=tuple(scopes),
        default_tool_scopes=default,
        tools=tools,
        resource_schemes=_resource_schemes(table, where),
        notice_tool=notice_tool,
        notice=notice,
        tool_scope=legacy,
        tool_scopes=per_tool,
        prompts=_name_map(table, "prompts", "public_prompt_names", prefix, where),
        timeout_seconds=float(timeout),
    )


def _check_scope_vocabulary(backends: dict[str, BackendConfig]) -> None:
    owner: dict[str, str] = {}
    for backend in backends.values():
        for scope in backend.scopes:
            if scope in owner:
                raise ConfigError(f"scope '{scope}' is declared by two backends: {owner[scope]}, {backend.name}")
            owner[scope] = backend.name


def _check_resource_schemes(backends: dict[str, BackendConfig]) -> None:
    owner: dict[str, str] = {}
    for backend in backends.values():
        for scheme in backend.resource_schemes:
            if scheme in owner:
                raise ConfigError(f"resource URI scheme '{scheme}' is declared by two backends: "
                                  f"{owner[scheme]}, {backend.name}")
            owner[scheme] = backend.name


def _check_notices(config: GatewayConfig) -> None:
    """Nobody loses a backend without a notice (ADR 011)."""
    from .policy import notices_length  # policy imports this module

    if notices_length(config) > config.instructions_limit:
        raise ConfigError("gateway: the notices of all backends together do not fit in 'instructions_limit'; "
                          "shorten them or raise the limit")
    for client in config.clients.values():
        for backend in config.backends.values():
            if client.reaches(backend) and not client.may_use_tool(backend, backend.notice_tool):
                raise ConfigError(f"clients.{client.client_id}: it can use backend '{backend.name}', so it also needs "
                                  f"'{backend.tools[backend.notice_tool]}' in 'tools' and a scope for it: that tool "
                                  "carries the notice while the backend is down")


def _check_public_names(backends: dict[str, BackendConfig]) -> None:
    """ADR 004: public names are unique; the gateway refuses to start on a collision."""
    for kind in ("tools", "prompts"):
        pairs = [
            (public, f"{backend.name}.{original}")
            for backend in backends.values()
            for original, public in getattr(backend, kind).items()
        ]
        collisions = find_collisions(pairs)
        if collisions:
            detail = "; ".join(f"'{public}' from {', '.join(who)}" for public, who in sorted(collisions.items()))
            raise ConfigError(f"public {kind[:-1]} name collision: {detail}")


def _client(client_id: str, table: dict, backends: dict[str, BackendConfig]) -> ClientConfig:
    where = f"clients.{client_id}"
    if not isinstance(table, dict):
        raise ConfigError(f"{where} must be a table")
    scopes = frozenset(_str_list(table, "scopes", where))
    known = {scope for backend in backends.values() for scope in backend.scopes}
    unknown = scopes - known
    if unknown:
        raise ConfigError(f"{where}: unknown scopes {sorted(unknown)}")
    # ADR 002: a write scope needs the read scope of the same area.
    for scope in scopes:
        if scope.endswith(":write") and scope[: -len("write")] + "read" not in scopes:
            raise ConfigError(f"{where}: '{scope}' needs '{scope[: -len('write')]}read'")
    public_tools = {public for backend in backends.values() for public in backend.tools.values()}
    public_prompts = {public for backend in backends.values() for public in backend.prompts.values()}
    tools = frozenset(_str_list(table, "tools", where))
    prompts = frozenset(_str_list(table, "prompts", where, required=False))
    if tools - public_tools:
        raise ConfigError(f"{where}: allowlist names unknown public tools {sorted(tools - public_tools)}")
    if prompts - public_prompts:
        raise ConfigError(f"{where}: allowlist names unknown public prompts {sorted(prompts - public_prompts)}")
    return ClientConfig(client_id=client_id, scopes=scopes, tools=tools, prompts=prompts)


def parse_config(data: dict) -> GatewayConfig:
    gateway = data.get("gateway", {})
    if not isinstance(gateway, dict):
        raise ConfigError("'gateway' must be a table")
    limit = gateway.get("instructions_limit", DEFAULT_INSTRUCTIONS_LIMIT)
    if not isinstance(limit, int) or limit < 500:
        raise ConfigError("gateway: 'instructions_limit' must be an integer >= 500")
    raw_backends = data.get("backends")
    if not isinstance(raw_backends, dict) or not raw_backends:
        raise ConfigError("at least one [backends.<name>] table is required")
    backends = {name: _backend(name, table) for name, table in raw_backends.items()}
    _check_scope_vocabulary(backends)
    _check_public_names(backends)
    _check_resource_schemes(backends)
    raw_clients = data.get("clients")
    if not isinstance(raw_clients, dict) or not raw_clients:
        raise ConfigError("at least one [clients.<id>] table is required")
    clients = {cid: _client(cid, table, backends) for cid, table in raw_clients.items()}
    config = GatewayConfig(backends=backends, clients=clients, instructions_limit=limit)
    _check_notices(config)
    return config


def load_config(path: str | Path) -> GatewayConfig:
    try:
        with open(path, "rb") as handle:
            data = tomllib.load(handle)
    except OSError as exc:
        raise ConfigError(f"cannot read configuration file: {exc.strerror}") from None
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"invalid TOML: {exc}") from None
    return parse_config(data)


def load_backend_keys(config: GatewayConfig, environ: dict[str, str] | None = None) -> dict[str, bytes]:
    """Read one assertion key per backend from the environment (ADR 005).

    The value is base64url (padding optional) of at least 32 random bytes,
    the same rule as the training backend (its ADR 0012). The value is never
    printed.
    """
    env = os.environ if environ is None else environ
    keys: dict[str, bytes] = {}
    for backend in config.backends.values():
        try:
            key = decode_key(env.get(backend.key_env, ""))
        except ValueError:
            key = b""
        if len(key) < MIN_KEY_BYTES:
            raise ConfigError(
                f"backend '{backend.name}': environment variable {backend.key_env} must hold "
                f"base64url of at least {MIN_KEY_BYTES} bytes"
            )
        keys[backend.name] = key
    return keys
