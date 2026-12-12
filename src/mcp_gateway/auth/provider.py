"""OAuthAuthorizationServerProvider backed by auth.db (ADR 006).

Copied from the knowledge-base backend and adapted: the scope vocabulary comes
from the gateway configuration, and every token is bound to the gateway's own
resource. Refresh rotation with a 60-second grace window follows that
backend's ADR 016: no token is ever stored in plaintext.
"""

from __future__ import annotations

import time

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    TokenError,
)
from mcp.shared.auth import InvalidRedirectUriError, InvalidScopeError, OAuthClientInformationFull, OAuthToken
from pydantic import AnyUrl, PrivateAttr

from . import logging as authlog
from .config import AuthConfig
from .github import GitHubIdentity
from .loopback import is_loopback_redirect
from .scopes import ScopeCatalog
from .security import digest, new_id, new_token
from .store import (
    ACCESS_TTL_SECONDS,
    AUTH_CODE_TTL_SECONDS,
    REFRESH_TTL_SECONDS,
    REUSE_GRACE_SECONDS,
    AuthCodeRow,
    AuthStore,
    ClientRow,
    PendingRequest,
    TokenRow,
)

CODE_TTL = AUTH_CODE_TTL_SECONDS


class GatewayClientInformation(OAuthClientInformationFull):
    """Client record the SDK checks before ``GatewayOAuthProvider.authorize``.

    mcp 2.3.0 ``AuthorizationHandler.handle`` calls ``validate_scope`` and, on
    ``InvalidScopeError``, redirects with ``invalid_scope`` without reaching the
    provider. RFC 6749 §3.3 allows issuing a narrower scope than requested.
    """

    _known_scopes: frozenset[str] = PrivateAttr(default_factory=frozenset)
    # The handler calls validate_redirect_uri again while building the error response.
    _redirect_refusal_logged: bool = PrivateAttr(default=False)
    # ADR 008: set only for a client that enabled loopback redirect URIs.
    _loopback_path: str | None = PrivateAttr(default=None)

    def validate_scope(self, requested_scope: str | None) -> list[str] | None:
        if requested_scope is None:
            return None
        requested = requested_scope.split(" ")
        if any(scope not in self._known_scopes for scope in requested):
            authlog.event(authlog.AUTHORIZE_DENIED, "invalid_scope")
            raise InvalidScopeError("invalid scope")
        allowed = set() if self.scope is None else set(self.scope.split(" "))
        granted = [scope for scope in requested if scope in allowed]
        if not granted:
            authlog.event(authlog.AUTHORIZE_DENIED, "invalid_scope")
            raise InvalidScopeError("invalid scope")
        if len(granted) != len(requested):
            authlog.event(authlog.AUTHORIZE_SCOPE_NARROWED, "ok")
        return granted

    def validate_redirect_uri(self, redirect_uri: AnyUrl | None) -> AnyUrl:
        # Second barrier: LoopbackRedirectMiddleware already checked the raw value (ADR 008).
        if redirect_uri is not None and is_loopback_redirect(str(redirect_uri), self._loopback_path):
            return redirect_uri
        try:
            return super().validate_redirect_uri(redirect_uri)
        except InvalidRedirectUriError:
            if not self._redirect_refusal_logged:
                self._redirect_refusal_logged = True
                authlog.event(authlog.AUTHORIZE_DENIED, "invalid_request")
            raise


class GatewayOAuthProvider:
    """Authorization server for the gateway. GitHub is used only after authorize() redirects."""

    def __init__(self, config: AuthConfig, store: AuthStore, github: GitHubIdentity, scopes: ScopeCatalog) -> None:
        self.config = config
        self.store = store
        self.github = github
        self.scopes = scopes

    def client_row(self, client_id: str) -> ClientRow | None:
        return self.store.get_client(client_id)

    def _client_info(self, client_id: str) -> OAuthClientInformationFull | None:
        row = self.store.get_client(client_id)
        if row is None:
            authlog.event(authlog.CLIENT_UNKNOWN, "denied")
            return None
        info = GatewayClientInformation(
            client_id=row.client_id,
            client_secret=row.secret_digest,
            redirect_uris=[AnyUrl(uri) for uri in row.redirect_uris],
            token_endpoint_auth_method="client_secret_post",
            grant_types=["authorization_code", "refresh_token"],
            scope=" ".join(row.max_scopes),
        )
        info._known_scopes = frozenset(self.scopes.all)
        info._loopback_path = row.loopback_path if row.allow_loopback else None
        return info

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        return self._client_info(client_id)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        raise NotImplementedError("dynamic client registration is disabled")

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        self.store.purge_idle_clients()
        self.store.purge_expired()
        resource = str(self.config.resource_server_url)
        if params.resource and params.resource.rstrip("/") != resource:
            authlog.event(authlog.AUTHORIZE_DENIED, "invalid_target")
            raise AuthorizeError(error="invalid_target", error_description="invalid resource")
        # validate_scope already narrowed a known request to the client maximum.
        # Without a scope parameter, the consent page offers the client maximum, all unticked.
        scopes = list(params.scopes or (client.scope or "").split())
        if any(not self.scopes.is_known(s) for s in scopes):
            authlog.event(authlog.AUTHORIZE_DENIED, "invalid_scope")
            raise AuthorizeError(error="invalid_scope", error_description="unknown scope")
        pending_id = new_id()
        github_state = new_id(24)
        now = int(time.time())
        self.store.save_pending(
            PendingRequest(
                id=pending_id,
                github_state=github_state,
                client_id=client.client_id,
                code_challenge=params.code_challenge,
                redirect_uri=str(params.redirect_uri),
                redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
                resource=resource,
                scopes=scopes,
                client_state=params.state,
                created_at=now,
                state_used=False,
                github_ok=False,
                consent_csrf=None,
            )
        )
        self.store.touch_client(client.client_id, now)
        # ADR 006: always the gateway's own callback, never GitHub's default.
        return self.github.authorization_url(state=github_state, redirect_uri=self.config.github_callback_url)

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        row = self.store.get_auth_code(digest(self.config.token_pepper, authorization_code))
        if row is None or row.client_id != client.client_id:
            return None
        if row.consumed:
            # RFC 6749 §4.1.2: a code presented twice revokes the tokens it already issued.
            if row.family_id:
                self.store.revoke_family(row.family_id)
                authlog.event(authlog.CODE_REUSE_REVOKED, "revoked")
            return None
        if row.expires_at < int(time.time()):
            return None
        return AuthorizationCode(
            code=authorization_code,
            scopes=row.scopes,
            expires_at=float(row.expires_at),
            client_id=row.client_id,
            code_challenge=row.code_challenge,
            redirect_uri=AnyUrl(row.redirect_uri),
            redirect_uri_provided_explicitly=row.redirect_uri_provided_explicitly,
            resource=row.resource,
            subject=row.subject,
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        code_digest = digest(self.config.token_pepper, authorization_code.code)
        family_id = new_id()
        if not self.store.consume_auth_code(code_digest, family_id):
            raise TokenError(error="invalid_grant", error_description="invalid authorization code")
        return self._issue_pair(
            client_id=client.client_id,
            scopes=authorization_code.scopes,
            resource=authorization_code.resource,
            subject=authorization_code.subject,
            family_id=family_id,
        )

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        row = self.store.get_refresh_token(digest(self.config.token_pepper, refresh_token))
        if row is None or row.client_id != client.client_id:
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=row.client_id,
            scopes=row.scopes,
            expires_at=row.expires_at,
            resource=row.resource,
            subject=row.subject,
        )

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        old_digest = digest(self.config.token_pepper, refresh_token.token)
        row = self.store.get_refresh_token(old_digest)
        now = int(time.time())
        if row is None:
            raise TokenError(error="invalid_grant", error_description="invalid refresh token")

        self.store.purge_expired_graces(now)

        if row.revoked and not self.store.family_has_live_tokens(row.family_id):
            raise TokenError(error="invalid_grant", error_description="invalid refresh token")

        if row.expires_at < now and not row.revoked:
            raise TokenError(error="invalid_grant", error_description="invalid refresh token")

        claimed = self.store.try_rotate_refresh(old_digest, row.family_id, now)
        if claimed:
            new_tokens = self._issue_pair(
                client_id=client.client_id,
                scopes=scopes,
                resource=row.resource,
                subject=row.subject,
                family_id=row.family_id,
            )
            authlog.event(authlog.TOKEN_REFRESHED, "ok")
            return new_tokens

        grace = self.store.get_grace(old_digest)
        if grace is not None and now - grace.rotated_at <= REUSE_GRACE_SECONDS:
            if not self.store.family_has_live_tokens(row.family_id):
                raise TokenError(error="invalid_grant", error_description="invalid refresh token")
            new_tokens = self._issue_pair(
                client_id=client.client_id,
                scopes=scopes,
                resource=row.resource,
                subject=row.subject,
                family_id=row.family_id,
            )
            authlog.event(authlog.TOKEN_REFRESHED, "grace")
            return new_tokens

        if row.revoked:
            self.store.revoke_family(row.family_id)
            authlog.event(authlog.REFRESH_REUSE_REVOKED, "revoked")
            raise TokenError(error="invalid_grant", error_description="refresh token reuse")

        raise TokenError(error="invalid_grant", error_description="invalid refresh token")

    async def load_access_token(self, token: str) -> AccessToken | None:
        row = self.store.get_access_token(digest(self.config.token_pepper, token))
        if row is None or row.revoked:
            return None
        if row.expires_at < int(time.time()):
            return None
        return AccessToken(
            token=token,
            client_id=row.client_id,
            scopes=row.scopes,
            expires_at=row.expires_at,
            resource=row.resource,
            subject=row.subject,
        )

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        self.store.revoke_token_digest(digest(self.config.token_pepper, token.token))
        authlog.event(authlog.TOKEN_REVOKED, "ok")

    def issue_authorization_code(self, pending: PendingRequest, granted_scopes: list[str], subject: str) -> str:
        code = new_token()
        now = int(time.time())
        self.store.save_auth_code(
            AuthCodeRow(
                code_digest=digest(self.config.token_pepper, code),
                client_id=pending.client_id,
                scopes=granted_scopes,
                expires_at=now + CODE_TTL,
                code_challenge=pending.code_challenge,
                redirect_uri=pending.redirect_uri,
                redirect_uri_provided_explicitly=pending.redirect_uri_provided_explicitly,
                resource=pending.resource,
                subject=subject,
                consumed=False,
            )
        )
        self.store.delete_pending(pending.id)
        return code

    def _issue_pair(
        self,
        *,
        client_id: str,
        scopes: list[str],
        resource: str | None,
        subject: str | None,
        family_id: str,
    ) -> OAuthToken:
        now = int(time.time())
        access = new_token()
        refresh = new_token()
        for value, ttl, save in (
            (access, ACCESS_TTL_SECONDS, self.store.save_access_token),
            (refresh, REFRESH_TTL_SECONDS, self.store.save_refresh_token),
        ):
            save(
                TokenRow(
                    token_digest=digest(self.config.token_pepper, value),
                    client_id=client_id,
                    scopes=scopes,
                    expires_at=now + ttl,
                    resource=resource,
                    subject=subject,
                    family_id=family_id,
                    revoked=False,
                )
            )
        self.store.touch_client(client_id, now)
        return OAuthToken(
            access_token=access,
            token_type="bearer",
            expires_in=ACCESS_TTL_SECONDS,
            scope=" ".join(scopes) if scopes else None,
            refresh_token=refresh,
        )
