"""Command line: start the gateway in one of three modes, or manage the authorization server.

    mcp-gateway --config gateway.toml --public-url https://gateway.example.invalid --auth-db /data/auth/auth.db
    mcp-gateway --config gateway.toml --insecure-dev-no-auth --dev-client <id>
    mcp-gateway --config gateway.toml --private-no-auth --private-client <id> --host 0.0.0.0
    mcp-gateway auth create-client | set-scopes | revoke-all ...

- **OAuth** (ADR 006): the public mode. Bearer tokens on /mcp, the embedded
  authorization server, GitHub login restricted to one numeric user id.
- **Local development** (`--insecure-dev-no-auth`): no authentication, every
  request acts as one configured client, loopback address only.
- **Private listener** (`--private-no-auth`): no OAuth; every request needs the
  static bearer `GATEWAY_PRIVATE_TOKEN` and acts as one configured client. For
  a container on the internal network reached through the SSH tunnel. Never
  attached to the reverse proxy; the deployment check enforces that
  (docs/deploy.md).

Exactly one mode must be chosen; every refusal happens before a port opens.
"""

from __future__ import annotations

import argparse
import ipaddress
import os
import sys
import uuid
from dataclasses import dataclass, field
from typing import Any

import anyio

from . import audit, safe_logging
from .backend import BackendClient, BackendFailure, BackendRedirect, BackendTimeout
from .catalog import CatalogError, build_catalog
from .config import ConfigError, GatewayConfig, load_backend_keys, load_config
from .policy import ClientView
from .private import PrivateBearerMiddleware, load_private_token
from .server import build_app, build_server

EXIT_REFUSED = 2
EXIT_BACKEND = 1
DEV_FLAG = "--insecure-dev-no-auth"
PRIVATE_FLAG = "--private-no-auth"

MODE_OAUTH = "oauth"
MODE_DEV = "dev"
MODE_PRIVATE = "private"
# Secrets that only the OAuth container needs; the private listener refuses them.
OAUTH_SECRET_ENV = ("GITHUB_CLIENT_SECRET", "GATEWAY_TOKEN_PEPPER")

NO_MODE_REFUSAL = (
    "refusing to start: choose one mode. OAuth: --public-url and --auth-db, with the OAuth settings in "
    f"the environment. Local development without authentication: {DEV_FLAG} and --dev-client <id>, on a "
    f"loopback address. Private listener without authentication, internal network only: {PRIVATE_FLAG} "
    "and --private-client <id>."
)


class StartupRefused(Exception):
    def __init__(self, message: str, code: int = EXIT_REFUSED):
        super().__init__(message)
        self.code = code


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    # No abbreviations: `--private-no` must not start the private mode, because the
    # deploy check looks for the full flag name.
    parser = argparse.ArgumentParser(prog="mcp-gateway", description=__doc__.splitlines()[0], allow_abbrev=False)
    parser.add_argument("--config", required=True, help="path to the gateway TOML file")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    oauth = parser.add_argument_group("OAuth mode (ADR 006)")
    oauth.add_argument("--public-url", help="public base URL, scheme and host only, e.g. https://gateway.example.invalid")
    oauth.add_argument("--auth-db", help="path of the authorization database (auth.db)")
    dev = parser.add_argument_group("local development mode")
    dev.add_argument(DEV_FLAG, dest="insecure_dev", action="store_true",
                     help="local development only: no authentication, loopback address only")
    dev.add_argument("--dev-client", help="client id from the configuration that every request acts as")
    private = parser.add_argument_group("private listener mode")
    private.add_argument(PRIVATE_FLAG, dest="private_no_auth", action="store_true",
                         help="no OAuth, a static bearer from GATEWAY_PRIVATE_TOKEN; for the internal network "
                              "behind the SSH tunnel; never on the proxy")
    private.add_argument("--private-client", help="client id from the configuration that every request acts as")
    private.add_argument("--allowed-host", action="append", default=[],
                         help="extra Host header value accepted on /mcp (repeatable), e.g. gateway-private:8080")
    oauth.add_argument("--forwarded-allow-ips",
                       help="addresses or networks of the reverse proxy whose X-Forwarded-For is trusted, "
                            "so the rate limit sees the real client address (e.g. 172.18.0.0/16)")
    return parser.parse_args(argv)


@dataclass
class Mode:
    name: str
    client_id: str | None = None
    auth: Any = None  # AuthConfig in OAuth mode
    allowed_hosts: list[str] = field(default_factory=list)
    allowed_origins: list[str] = field(default_factory=list)
    private_token: str | None = None  # the static bearer, in private mode
    provider: Any = None  # the authorization server, in OAuth mode
    starlette: Any = None  # the app before the OAuth middlewares, for its lifespan in tests


def _oauth_requested(args: argparse.Namespace) -> bool:
    return bool(getattr(args, "public_url", None) or getattr(args, "auth_db", None))


def check_mode(args: argparse.Namespace, config: GatewayConfig, environ: dict[str, str] | None = None) -> Mode:
    """Choose exactly one mode from the flags, or refuse to start."""
    oauth = _oauth_requested(args)
    dev = bool(getattr(args, "insecure_dev", False))
    private = bool(getattr(args, "private_no_auth", False))
    chosen = [name for name, on in ((MODE_OAUTH, oauth), (MODE_DEV, dev), (MODE_PRIVATE, private)) if on]
    if len(chosen) > 1:
        raise StartupRefused(f"refusing to start: modes {', '.join(chosen)} cannot be combined. {NO_MODE_REFUSAL}")
    if not chosen:
        raise StartupRefused(NO_MODE_REFUSAL)

    if dev:
        if not args.dev_client:
            raise StartupRefused(NO_MODE_REFUSAL)
        if not is_loopback(args.host):
            raise StartupRefused(f"refusing to start: {DEV_FLAG} binds only a loopback address, not '{args.host}'")
        if args.dev_client not in config.clients:
            raise StartupRefused(f"refusing to start: --dev-client '{args.dev_client}' is not in the configuration")
        return Mode(MODE_DEV, client_id=args.dev_client)

    if private:
        client = getattr(args, "private_client", None)
        if not client:
            raise StartupRefused(f"refusing to start: {PRIVATE_FLAG} needs --private-client <id>")
        if client not in config.clients:
            raise StartupRefused(f"refusing to start: --private-client '{client}' is not in the configuration")
        env = os.environ if environ is None else environ
        present = [name for name in OAUTH_SECRET_ENV if (env.get(name) or "").strip()]
        if present:
            raise StartupRefused(f"refusing to start: {PRIVATE_FLAG} must not receive OAuth secrets "
                                 f"({', '.join(present)}); remove them from this container's environment")
        try:
            token = load_private_token(env)
        except ValueError as exc:
            raise StartupRefused(f"refusing to start: {PRIVATE_FLAG} needs a static bearer: {exc}") from None
        hosts = list(getattr(args, "allowed_host", []) or [])
        # Through the SSH tunnel the Host header is a loopback name with the local port.
        return Mode(MODE_PRIVATE, client_id=client, private_token=token,
                    allowed_hosts=["127.0.0.1:*", "localhost:*", *hosts],
                    allowed_origins=["http://127.0.0.1:*", "http://localhost:*"])

    from .auth.config import load_auth_config

    try:
        auth = load_auth_config(public_url=args.public_url or "", auth_db=args.auth_db or "", env=environ)
    except ValueError as exc:
        raise StartupRefused(f"refusing to start: {exc}") from None
    return Mode(MODE_OAUTH, auth=auth, allowed_hosts=[auth.public_host], allowed_origins=[auth.public_url])


async def prepare(args: argparse.Namespace, *, github=None):
    """Load, check and discover. Every refusal happens before a port is opened."""
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        raise StartupRefused(f"refusing to start: {exc}") from None
    mode = check_mode(args, config)
    try:
        keys = load_backend_keys(config)
    except ConfigError as exc:
        raise StartupRefused(f"refusing to start: {exc}") from None
    backends = {name: BackendClient(backend, keys[name]) for name, backend in config.backends.items()}
    snapshots = {}
    for name, client in backends.items():
        try:
            snapshots[name] = await client.discover(uuid.uuid4().hex)
        except (BackendFailure, BackendTimeout) as exc:
            reasons = []
            if isinstance(exc, BackendRedirect):
                reasons.append(f"backend '{name}' cannot be used: its configured URL answers with a redirect. "
                               "Configure the URL that answers directly")
            if exc.by_gateway:
                reasons.append(f"the gateway failed while reading backend '{name}': the error is in the gateway, "
                               "and the log shows where")
            if not reasons:
                reasons.append(f"backend '{name}' is not reachable: {type(exc).__name__}")
            raise StartupRefused(". Also, ".join(reasons), EXIT_BACKEND) from None
    try:
        catalog = build_catalog(config, snapshots)
    except CatalogError as exc:
        raise StartupRefused(f"refusing to start: {exc.public}") from None

    if mode.name == MODE_OAUTH:
        from .auth.app import TokenViews, app_auth_kwargs, build_provider, extra_routes, wrap_app

        provider = build_provider(mode.auth, config, github)
        views = TokenViews(provider, config, catalog)
        server = build_server(views, backends, views.instructions)
        app = build_app(server, host=args.host, port=args.port, allowed_hosts=mode.allowed_hosts,
                        allowed_origins=mode.allowed_origins, auth_kwargs=app_auth_kwargs(mode.auth, provider),
                        extra_routes=extra_routes(mode.auth, provider))
        mode.provider, mode.starlette = provider, app
        return wrap_app(app, provider), mode

    view = ClientView(client=config.clients[mode.client_id], config=config, catalog=catalog)
    server = build_server(lambda ctx: view, backends, view.instructions())
    app = build_app(server, host=args.host, port=args.port, allowed_hosts=mode.allowed_hosts,
                    allowed_origins=mode.allowed_origins)
    mode.starlette = app
    if mode.name == MODE_PRIVATE:
        return PrivateBearerMiddleware(app, mode.private_token), mode
    return app, mode


def _warn(mode: Mode) -> None:
    if mode.name == MODE_DEV:
        message = (f"WARNING: {DEV_FLAG}: no authentication. Every request acts as client "
                   f"'{mode.client_id}'. Local development only.")
    elif mode.name == MODE_PRIVATE:
        message = (f"WARNING: {PRIVATE_FLAG}: no OAuth; a static bearer guards /mcp. Every request acts as "
                   f"client '{mode.client_id}'. Internal network only; never attach this listener to the proxy.")
    else:
        return
    print(message, file=sys.stderr, flush=True)


async def serve(args: argparse.Namespace) -> None:
    import uvicorn  # comes with the MCP SDK

    app, mode = await prepare(args)
    if mode.name == MODE_OAUTH:
        from .auth.logging import GATEWAY_START, configure_auth_logging, event

        configure_auth_logging()
    _warn(mode)
    # uvicorn gets no logging config of its own (`server_options`), so its lines go
    # through the content-free root handler. The auth logger does not propagate and
    # keeps its handler. Re-apply it after Config(), then emit the startup line: a
    # silent process was a level and a missing event, not a blocked stream.
    config = uvicorn.Config(app, **server_options(args, mode))
    if mode.name == MODE_OAUTH:
        configure_auth_logging()
        event(GATEWAY_START, "ok")
    await uvicorn.Server(config).serve()


def server_options(args: argparse.Namespace, mode: Mode) -> dict:
    """uvicorn settings. X-Forwarded-For is trusted only from the proxy addresses
    given (OAuth mode), so the rate limit keys anonymous routes by the real client
    address behind the proxy; otherwise the header is ignored."""
    forwarded = getattr(args, "forwarded_allow_ips", None) if mode.name == MODE_OAUTH else None
    return {"host": args.host, "port": args.port, "log_config": None, "log_level": "warning", "access_log": False,
            "server_header": False, "proxy_headers": bool(forwarded),
            "forwarded_allow_ips": forwarded or "127.0.0.1"}


def main(argv: list[str] | None = None) -> int:
    safe_logging.configure()
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["auth"]:
        from .auth.cli import run_auth_command

        return run_auth_command(argv[1:])
    audit.configure()
    args = parse_args(argv)
    try:
        anyio.run(serve, args)
    except StartupRefused as exc:
        print(f"mcp-gateway: {exc}", file=sys.stderr)
        return exc.code
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
