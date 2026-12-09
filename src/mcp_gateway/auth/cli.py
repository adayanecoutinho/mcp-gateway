"""`mcp-gateway auth ...`: create the pre-registered client, change its scopes, revoke everything.

Run on the server, inside the gateway container. The client secret is shown
once and stored only as a digest. The redirect URI is always Claude's callback.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from ..config import ConfigError, GatewayConfig, load_config
from .config import CLAUDE_REDIRECT_URI, PEPPER_ENV
from .scopes import ScopeCatalog
from .security import digest, new_token
from .store import AuthStore


def parse_auth_args(argv: list[str]) -> argparse.Namespace:
    # No abbreviations: a flag is read only under its full name.
    parser = argparse.ArgumentParser(prog="mcp-gateway auth", description="manage the gateway authorization server",
                                     allow_abbrev=False)
    sub = parser.add_subparsers(dest="auth_command", required=True)

    create = sub.add_parser("create-client", help="register a confidential client for Claude; shows its secret once")
    create.add_argument("--config", required=True, help="gateway TOML file")
    create.add_argument("--auth-db", type=Path, required=True)
    create.add_argument("--client", required=True, help="the [clients.<name>] profile that holds its allowlist")
    create.add_argument("--max-scopes", help="comma-separated scopes (default: all scopes of the profile)")

    set_scopes = sub.add_parser("set-scopes", help="change the maximum scopes of a client (no new secret)")
    set_scopes.add_argument("--config", required=True, help="gateway TOML file")
    set_scopes.add_argument("--auth-db", type=Path, required=True)
    set_scopes.add_argument("--client-id", required=True)
    set_scopes.add_argument("--max-scopes", required=True, help="comma-separated scopes")

    revoke = sub.add_parser("revoke-all", help="sign out every client: revoke all tokens, codes and pending logins")
    revoke.add_argument("--auth-db", type=Path, required=True)
    for subcommand in sub.choices.values():
        subcommand.allow_abbrev = False
    return parser.parse_args(argv)


def _error(message: str) -> int:
    print(f"error: {message}", file=sys.stderr)
    return 1


def _scopes(raw: str, config: GatewayConfig, profile: str) -> tuple[list[str], str | None]:
    scopes = list(dict.fromkeys(s.strip() for s in raw.split(",") if s.strip()))
    problem = ScopeCatalog(config).problem(scopes)
    if problem:
        return scopes, problem
    beyond = sorted(set(scopes) - config.clients[profile].scopes)
    if beyond:
        return scopes, f"scope(s) beyond the maximum of profile '{profile}': {', '.join(beyond)}"
    return scopes, None


def _load(path: str) -> GatewayConfig | None:
    try:
        return load_config(path)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return None


def run_auth_command(argv: list[str], environ: dict[str, str] | None = None) -> int:
    args = parse_auth_args(argv)
    env = os.environ if environ is None else environ

    if args.auth_command in ("revoke-all", "set-scopes"):
        # Never create a database here: a wrong path must fail, not report success.
        try:
            existing = AuthStore(args.auth_db, create=False)
        except FileNotFoundError:
            return _error(f"no authorization database at {args.auth_db}; nothing was changed")

    if args.auth_command == "revoke-all":
        access, refresh = existing.revoke_all_tokens()
        print(f"revoked {access} access and {refresh} refresh tokens, all codes and pending logins",
              file=sys.stderr)
        return 0

    config = _load(args.config)
    if config is None:
        return 1

    if args.auth_command == "set-scopes":
        store = existing
        row = store.get_client(args.client_id)
        if row is None or row.profile not in config.clients:
            return _error("client not found")
        scopes, problem = _scopes(args.max_scopes, config, row.profile)
        if problem:
            return _error(problem)
        store.set_client_scopes(args.client_id, scopes)
        print("ok")  # nothing about the client, and no secret is created
        return 0

    # create-client
    pepper = (env.get(PEPPER_ENV) or "").strip()
    if not pepper:
        return _error(f"{PEPPER_ENV} is required")
    if args.client not in config.clients:
        return _error(f"profile '{args.client}' is not in the configuration")
    raw = args.max_scopes if args.max_scopes is not None else ",".join(sorted(config.clients[args.client].scopes))
    scopes, problem = _scopes(raw, config, args.client)
    if problem:
        return _error(problem)
    client_id = new_token()
    while client_id.startswith("-"):  # an id must be usable as a command-line value
        client_id = new_token()
    secret = new_token()
    AuthStore(args.auth_db).add_client(
        client_id, digest(env[PEPPER_ENV], secret), [CLAUDE_REDIRECT_URI], scopes, profile=args.client
    )
    print(f"client_id: {client_id}")
    print(f"client_secret: {secret}")
    print("Store the secret now; it will not be shown again.", file=sys.stderr)
    return 0
