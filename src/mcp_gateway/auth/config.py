"""OAuth-mode configuration (ADR 006). Secrets come from the environment, never from flags.

The gateway has its own issuer, resource and token pepper. The GitHub client id
and secret are the ones of the OAuth App shared with the knowledge-base backend.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

PEPPER_ENV = "GATEWAY_TOKEN_PEPPER"
REQUIRED_ENV = (
    "GITHUB_CLIENT_ID",
    "GITHUB_CLIENT_SECRET",
    "ALLOWED_GITHUB_USER_ID",
    PEPPER_ENV,
)
MIN_PEPPER_CHARS = 32
GITHUB_CALLBACK_PATH = "/oauth/github/callback"
MCP_PATH = "/mcp"
# Claude's published OAuth callback: the registered redirect URI of every client.
# A client may also accept loopback redirect URIs, if enabled for it (ADR 008).
CLAUDE_REDIRECT_URI = "https://claude.ai/api/mcp/auth_callback"


@dataclass(frozen=True)
class AuthConfig:
    github_client_id: str
    github_client_secret: str
    allowed_github_user_id: int
    token_pepper: str
    public_url: str
    auth_db: Path
    issuer_url: str
    resource_server_url: str

    @property
    def github_callback_url(self) -> str:
        return f"{self.public_url}{GITHUB_CALLBACK_PATH}"

    @property
    def public_host(self) -> str:
        return urlparse(self.public_url).netloc


def normalize_public_url(url: str) -> str:
    """`https://host[:port]`, without a path. Raises ValueError otherwise."""
    value = (url or "").strip().rstrip("/")
    parsed = urlparse(value)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError("--public-url must be an https URL")
    if parsed.path or parsed.query or parsed.fragment or parsed.username or parsed.password:
        raise ValueError("--public-url must be scheme and host only, without a path")
    return value


def missing_auth_settings(
    *,
    public_url: str | None,
    auth_db: Path | str | None,
    env: dict[str, str] | None = None,
) -> list[str]:
    """Names of the required settings that are missing. Used to refuse start-up. Never values."""
    source = os.environ if env is None else env
    missing = [name for name in REQUIRED_ENV if not (source.get(name) or "").strip()]
    if not (public_url or "").strip():
        missing.append("--public-url")
    if not auth_db:
        missing.append("--auth-db")
    return missing


def load_auth_config(*, public_url: str, auth_db: Path | str, env: dict[str, str] | None = None) -> AuthConfig:
    source = os.environ if env is None else env
    missing = missing_auth_settings(public_url=public_url, auth_db=auth_db, env=dict(source))
    if missing:
        raise ValueError("missing OAuth settings: " + ", ".join(missing))

    raw_id = source["ALLOWED_GITHUB_USER_ID"].strip()
    if not raw_id.isdigit() or int(raw_id) <= 0:
        raise ValueError("ALLOWED_GITHUB_USER_ID must be a positive numeric GitHub user id")
    pepper = source[PEPPER_ENV]
    if len(pepper.strip()) < MIN_PEPPER_CHARS:
        raise ValueError(f"{PEPPER_ENV} must hold at least {MIN_PEPPER_CHARS} characters")

    base = normalize_public_url(public_url)
    return AuthConfig(
        github_client_id=source["GITHUB_CLIENT_ID"].strip(),
        github_client_secret=source["GITHUB_CLIENT_SECRET"].strip(),
        allowed_github_user_id=int(raw_id),
        token_pepper=pepper,
        public_url=base,
        auth_db=Path(auth_db),
        issuer_url=base,
        resource_server_url=f"{base}{MCP_PATH}",
    )
