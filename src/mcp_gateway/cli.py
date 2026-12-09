"""Command line: `mcp-gateway --config gateway.toml --insecure-dev-no-auth --dev-client <id>`.

OAuth is not implemented yet. The only mode is local development without
authentication, and it refuses to start unless the operator passes the
explicit flag and binds a loopback address.
"""

from __future__ import annotations

import argparse
import ipaddress
import logging
import sys
import uuid

import anyio

from . import audit
from .backend import BackendClient, BackendFailure, BackendTimeout
from .catalog import CatalogError, build_catalog
from .config import ConfigError, GatewayConfig, load_backend_keys, load_config
from .policy import ClientView
from .server import build_app, build_server

EXIT_REFUSED = 2
EXIT_BACKEND = 1
DEV_FLAG = "--insecure-dev-no-auth"

NO_AUTH_REFUSAL = (
    "refusing to start: OAuth is not implemented yet, so the only mode is local development "
    f"without authentication. Pass {DEV_FLAG} and --dev-client <id> to run it on a loopback address."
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
    parser = argparse.ArgumentParser(prog="mcp-gateway", description=__doc__.splitlines()[0])
    parser.add_argument("--config", required=True, help="path to the gateway TOML file")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument(DEV_FLAG, dest="insecure_dev", action="store_true",
                        help="local development only: no authentication, loopback address only")
    parser.add_argument("--dev-client", help="client id from the configuration that every request acts as")
    return parser.parse_args(argv)


def check_mode(args: argparse.Namespace, config: GatewayConfig) -> str:
    """Return the dev client id, or refuse to start."""
    if not args.insecure_dev or not args.dev_client:
        raise StartupRefused(NO_AUTH_REFUSAL)
    if not is_loopback(args.host):
        raise StartupRefused(f"refusing to start: {DEV_FLAG} binds only a loopback address, not '{args.host}'")
    if args.dev_client not in config.clients:
        raise StartupRefused(f"refusing to start: --dev-client '{args.dev_client}' is not in the configuration")
    return args.dev_client


async def prepare(args: argparse.Namespace):
    """Load, check and discover. Every refusal happens before a port is opened."""
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        raise StartupRefused(f"refusing to start: {exc}") from None
    client_id = check_mode(args, config)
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
            raise StartupRefused(f"backend '{name}' is not reachable: {type(exc).__name__}", EXIT_BACKEND) from None
    try:
        catalog = build_catalog(config, snapshots)
    except CatalogError as exc:
        raise StartupRefused(f"refusing to start: {exc}") from None
    view = ClientView(client=config.clients[client_id], config=config, catalog=catalog)
    server = build_server(lambda ctx: view, backends, view.instructions())
    return build_app(server, host=args.host, port=args.port)


async def serve(args: argparse.Namespace) -> None:
    import uvicorn  # comes with the MCP SDK

    app = await prepare(args)
    print(
        f"WARNING: {DEV_FLAG}: no authentication. Every request acts as client "
        f"'{args.dev_client}'. Local development only.",
        file=sys.stderr,
        flush=True,
    )
    config = uvicorn.Config(app, host=args.host, port=args.port, log_level="warning", access_log=False,
                            server_header=False)
    await uvicorn.Server(config).serve()


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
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
