"""GitHub is only an identity proof: exchange a code, read the numeric user id, discard the token.

Copied from the knowledge-base backend (ADR 006). The GitHub OAuth App is shared
with that backend, so the gateway always sends its own callback as
`redirect_uri`, in the authorization request and in the code exchange. Without
it, GitHub would fall back to the first callback of the app, which belongs to
the other service.
"""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager, nullcontext
from typing import Protocol
from urllib.parse import urlencode

import httpx2

AUTHORIZE_URL = "https://github.com/login/oauth/authorize"
TOKEN_URL = "https://github.com/login/oauth/access_token"
USER_URL = "https://api.github.com/user"
REVOKE_URL = "https://api.github.com/applications/{client_id}/token"
TIMEOUT = 10.0


class GitHubIdentity(Protocol):
    def authorization_url(self, *, state: str, redirect_uri: str) -> str: ...

    async def exchange_code(self, *, code: str, redirect_uri: str) -> str: ...

    async def fetch_user_id(self, access_token: str) -> int: ...

    async def revoke_token(self, access_token: str) -> None: ...


class HttpxGitHubIdentity:
    """Real GitHub OAuth, used only in production. Tests inject a fake or a mock transport."""

    def __init__(self, client_id: str, client_secret: str, http: httpx2.AsyncClient | None = None) -> None:
        self._client_id = client_id
        self._client_secret = client_secret
        self._http = http

    def authorization_url(self, *, state: str, redirect_uri: str) -> str:
        if not redirect_uri:
            raise ValueError("redirect_uri is required: the GitHub OAuth App is shared (ADR 006)")
        query = urlencode(
            {
                "client_id": self._client_id,
                "redirect_uri": redirect_uri,
                "state": state,
                "allow_signup": "false",
            }
        )
        return f"{AUTHORIZE_URL}?{query}"

    async def exchange_code(self, *, code: str, redirect_uri: str) -> str:
        if not redirect_uri:
            raise ValueError("redirect_uri is required: the GitHub OAuth App is shared (ADR 006)")
        async with self._client() as client:
            response = await client.post(
                TOKEN_URL,
                data={
                    "client_id": self._client_id,
                    "client_secret": self._client_secret,
                    "code": code,
                    "redirect_uri": redirect_uri,
                },
                headers={"Accept": "application/json"},
            )
            response.raise_for_status()
            payload = response.json()
        token = payload.get("access_token")
        if not token:
            raise RuntimeError("github token exchange failed")
        return str(token)

    async def fetch_user_id(self, access_token: str) -> int:
        async with self._client() as client:
            response = await client.get(
                USER_URL,
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Accept": "application/json",
                    "User-Agent": "mcp-gateway",
                },
            )
            response.raise_for_status()
            payload = response.json()
        return int(payload["id"])

    async def revoke_token(self, access_token: str) -> None:
        """Best effort: OAuth App tokens never expire, so delete it at GitHub once the id is read.

        A failure is ignored; the login already has what it needs and the token is never stored.
        """
        try:
            async with self._client() as client:
                await client.request(
                    "DELETE",
                    REVOKE_URL.format(client_id=self._client_id),
                    auth=(self._client_id, self._client_secret),
                    json={"access_token": access_token},
                    headers={"Accept": "application/vnd.github+json", "User-Agent": "mcp-gateway"},
                )
        except Exception:  # noqa: BLE001 - never let the cleanup break or log the login
            return

    def _client(self) -> AbstractAsyncContextManager[httpx2.AsyncClient]:
        # An injected client is owned by the caller and stays open between calls.
        if self._http is not None:
            return nullcontext(self._http)
        return httpx2.AsyncClient(timeout=TIMEOUT)


class FakeGitHubIdentity:
    """In-process GitHub stand-in for tests. No network. Records every redirect_uri it is given."""

    def __init__(self, user_id: int, *, fail_exchange: bool = False) -> None:
        self.user_id = user_id
        self.fail_exchange = fail_exchange
        self.exchanged_codes: list[str] = []
        self.discarded_tokens: list[str] = []
        self.redirect_uris: list[tuple[str, str]] = []
        self.revoked_tokens: list[str] = []

    def authorization_url(self, *, state: str, redirect_uri: str) -> str:
        self.redirect_uris.append(("authorize", redirect_uri))
        query = urlencode({"state": state, "redirect_uri": redirect_uri})
        return f"https://github.example.invalid/login/oauth/authorize?{query}"

    async def exchange_code(self, *, code: str, redirect_uri: str) -> str:
        self.redirect_uris.append(("exchange", redirect_uri))
        if self.fail_exchange:
            raise RuntimeError("github token exchange failed")
        self.exchanged_codes.append(code)
        return f"gho_fake_{code}"

    async def fetch_user_id(self, access_token: str) -> int:
        self.discarded_tokens.append(access_token)
        return self.user_id

    async def revoke_token(self, access_token: str) -> None:
        self.revoked_tokens.append(access_token)
