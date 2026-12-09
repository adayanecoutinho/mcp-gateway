"""Gateway configuration: backends, their exposed tools, and pre-registered clients.

The file is TOML (see `gateway.example.toml`). It holds no secret: each backend
names the environment variable that carries its assertion key (ADR 005).
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .assertion import decode_key
from .naming import default_public_name, find_collisions, validate_public_name

DEFAULT_INSTRUCTIONS_LIMIT = 8000
DEFAULT_BACKEND_TIMEOUT_SECONDS = 60.0
MIN_KEY_BYTES = 32


class ConfigError(Exception):
    """The configuration is invalid; the gateway must not start."""


@dataclass(frozen=True)
class BackendConfig:
    name: str
    url: str
    prefix: str
    key_env: str
    scopes: tuple[str, ...]
    tool_scope: str
    # Original backend tool name -> public name (ADR 004).
    tools: dict[str, str]
    # Original backend prompt name -> public name.
    prompts: dict[str, str] = field(default_factory=dict)
    timeout_seconds: float = DEFAULT_BACKEND_TIMEOUT_SECONDS


@dataclass(frozen=True)
class ClientConfig:
    client_id: str
    scopes: frozenset[str]
    tools: frozenset[str]
    prompts: frozenset[str] = frozenset()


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


def _backend(name: str, table: dict) -> BackendConfig:
    where = f"backends.{name}"
    if not isinstance(table, dict):
        raise ConfigError(f"{where} must be a table")
    prefix = _str(table, "prefix", where)
    scopes = _str_list(table, "scopes", where)
    tool_scope = _str(table, "tool_scope", where)
    if tool_scope not in scopes:
        raise ConfigError(f"{where}: 'tool_scope' must be one of its 'scopes'")
    timeout = table.get("timeout_seconds", DEFAULT_BACKEND_TIMEOUT_SECONDS)
    if not isinstance(timeout, (int, float)) or not 0 < timeout <= 200:
        raise ConfigError(f"{where}: 'timeout_seconds' must be a number in (0, 200]")
    return BackendConfig(
        name=name,
        url=_str(table, "url", where),
        prefix=prefix,
        key_env=_str(table, "key_env", where),
        scopes=tuple(scopes),
        tool_scope=tool_scope,
        tools=_name_map(table, "tools", "public_names", prefix, where),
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
    raw_clients = data.get("clients")
    if not isinstance(raw_clients, dict) or not raw_clients:
        raise ConfigError("at least one [clients.<id>] table is required")
    clients = {cid: _client(cid, table, backends) for cid, table in raw_clients.items()}
    return GatewayConfig(backends=backends, clients=clients, instructions_limit=limit)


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
