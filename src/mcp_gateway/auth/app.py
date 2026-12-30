"""Assemble the authorization server and resolve each request's client view from its token."""

from __future__ import annotations

import dataclasses
import hmac
from collections.abc import Callable

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import ProviderTokenVerifier
from mcp.server.auth.routes import create_protected_resource_routes
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from pydantic import AnyHttpUrl
from starlette.routing import Route
from starlette.types import ASGIApp

from ..catalog import Catalog
from ..config import GatewayConfig
from ..policy import ClientView
from .config import AuthConfig
from .github import GitHubIdentity, HttpxGitHubIdentity
from .middleware import ClientSecretDigestMiddleware, LoopbackRedirectMiddleware, RateLimitMiddleware
from .provider import GatewayOAuthProvider
from .routes import auth_page_routes
from .scopes import ScopeCatalog
from .security import digest
from .store import AuthStore

ROOT_RESOURCE_METADATA_PATH = "/.well-known/oauth-protected-resource"


class NotAuthorized(PermissionError):
    """No valid token, or the token's client or profile no longer exists."""


def build_auth_settings(config: AuthConfig, scopes: ScopeCatalog) -> AuthSettings:
    return AuthSettings(
        issuer_url=AnyHttpUrl(config.issuer_url),
        resource_server_url=AnyHttpUrl(config.resource_server_url),
        # RFC 8707: a token issued for any other resource is refused.
        validate_token_resource=True,
        # Pre-registered clients only: no registration endpoint (ADR 006).
        client_registration_options=ClientRegistrationOptions(enabled=False, valid_scopes=list(scopes.all)),
        revocation_options=RevocationOptions(enabled=True),
        identity_assertion_enabled=False,
    )


def build_provider(
    config: AuthConfig, gateway: GatewayConfig, github: GitHubIdentity | None = None
) -> GatewayOAuthProvider:
    identity = github or HttpxGitHubIdentity(config.github_client_id, config.github_client_secret)
    return GatewayOAuthProvider(config, AuthStore(config.auth_db), identity, ScopeCatalog(gateway))


def app_auth_kwargs(config: AuthConfig, provider: GatewayOAuthProvider) -> dict:
    """Keyword arguments for `streamable_http_app`: settings, provider and the bearer verifier.

    The low-level server only protects /mcp when a token verifier is passed.
    """
    return {
        "auth": build_auth_settings(config, provider.scopes),
        "auth_server_provider": provider,
        "token_verifier": ProviderTokenVerifier(provider),
    }


def extra_routes(config: AuthConfig, provider: GatewayOAuthProvider) -> list[Route]:
    """GitHub callback, consent, and the resource metadata also at the root path."""
    routes = auth_page_routes(provider)
    for route in create_protected_resource_routes(
        resource_url=AnyHttpUrl(config.resource_server_url),
        authorization_servers=[AnyHttpUrl(config.issuer_url)],
    ):
        if route.path != ROOT_RESOURCE_METADATA_PATH:
            routes.append(Route(ROOT_RESOURCE_METADATA_PATH, route.endpoint, methods=["GET", "OPTIONS"]))
    return routes


def wrap_app(app: ASGIApp, provider: GatewayOAuthProvider) -> ASGIApp:
    pepper = provider.config.token_pepper
    # Inside the digest middleware: /token reaches it with client_id in the form (ADR 008).
    app = LoopbackRedirectMiddleware(app, provider.store.get_client)
    app = ClientSecretDigestMiddleware(app, pepper)

    def is_authentic_client(client_id: str, secret: str) -> bool:
        row = provider.store.get_client(client_id)
        return row is not None and hmac.compare_digest(row.secret_digest, digest(pepper, secret))

    return RateLimitMiddleware(app, is_authentic_client=is_authentic_client)


class TokenViews:
    """The client view of the current request (ADR 002).

    Effective scopes = token scopes ∩ the client's maximum in auth.db ∩ its
    configuration profile. The allowlist comes from the profile. The audit
    line and the backend assertion carry the profile name, never the OAuth
    client id.
    """

    def __init__(self, provider: GatewayOAuthProvider, config: GatewayConfig,
                 catalog: Callable[[], Catalog]) -> None:
        self.provider = provider
        self.config = config
        self.catalog = catalog

    def __call__(self, _ctx=None) -> ClientView:
        token = get_access_token()
        if token is None:
            raise NotAuthorized("no access token")
        row = self.provider.client_row(token.client_id)
        if row is None or row.profile not in self.config.clients:
            raise NotAuthorized("unknown client")
        profile = self.config.clients[row.profile]
        scopes = frozenset(token.scopes) & frozenset(row.max_scopes) & profile.scopes
        client = dataclasses.replace(profile, scopes=scopes)
        return ClientView(client=client, config=self.config, catalog=self.catalog())

    def instructions(self) -> str | None:
        try:
            return self().instructions()
        except NotAuthorized:
            return None
