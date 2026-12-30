"""OAuth gate, ported from section 7 of the knowledge-base backend's ADR 015 and its ADR 016 (ADR 006).

The gateway app runs in process (httpx2 ASGI transport, with its lifespan) in
front of the fictional backend as a real process. GitHub is faked: no network.
Peppers, secrets and keys are generated at test time.
"""

from __future__ import annotations

import base64
import hashlib
import io
import logging
import os
import re
import secrets
import sqlite3
import time
from contextlib import asynccontextmanager, closing
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import anyio
import httpx2
import mcp_types as types
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import MCPError

from conftest import NOTICE, config_text, new_key, start_backend
from mcp_gateway import services
from mcp_gateway.backend import BackendClient, BackendFailure, BackendSnapshot
from mcp_gateway.auth.cli import run_auth_command
from mcp_gateway.auth.config import load_auth_config, missing_auth_settings
from mcp_gateway.auth.github import FakeGitHubIdentity, HttpxGitHubIdentity
from mcp_gateway.auth.logging import (
    AUTHORIZE_DENIED,
    AUTHORIZE_SCOPE_NARROWED,
    CLIENT_UNKNOWN,
    LOGIN_DENIED,
    LOGIN_OK,
    LOGGER_NAME,
    configure_auth_logging,
)
from mcp_gateway.auth.pages import safe_form_action_origin
from mcp_gateway.auth.security import digest, new_token
from mcp_gateway.auth.store import REUSE_GRACE_SECONDS, AuthStore, TokenRow
from mcp_gateway.cli import StartupRefused, parse_args, prepare

pytestmark = pytest.mark.anyio

PUBLIC_URL = "https://gateway.example.invalid"
RESOURCE = f"{PUBLIC_URL}/mcp"
CALLBACK = f"{PUBLIC_URL}/oauth/github/callback"
OTHER_RESOURCE = "https://brain.example.invalid/mcp"
ALLOWED_ID = 10000001
REDIRECT = "https://claude.ai/api/mcp/auth_callback"
ALLOWED_TOOLS = {"training_session_summary", "training_exercise_progression", "training_constraints",
                 "training_cycle_state"}

PROFILE = """
[clients.claude]
scopes = ["training:read", "training:write"]
tools = ["training_session_summary", "training_exercise_progression", "training_constraints",
         "training_cycle_state"]
prompts = ["training_weekly_review"]
"""

# Vocabulary of both backends. The brain process is not started: discovery is stubbed.
# The claude maximum is training:read plus the two brain read scopes.
BRAIN_AND_CLAUDE = """
[backends.brain]
url = "http://brain.internal.example.invalid/mcp"
prefix = "brain"
key_env = "GATEWAY_KEY_BRAIN"
scopes = ["brain:training:read", "brain:health:read", "brain:training:write", "brain:health:write"]
default_tool_scopes = ["brain:training:read", "brain:health:read"]
tools = ["search", "read_entry", "open_items"]
prompts = []
resource_schemes = []

[backends.brain.unavailable]
tool = "open_items"
notice = "The fictional records are unavailable or did not answer. Do not assume that nothing is recorded."

[clients.claude]
scopes = ["training:read", "brain:training:read", "brain:health:read"]
tools = ["training_session_summary", "training_exercise_progression", "training_constraints",
         "training_cycle_state", "brain_search", "brain_read_entry", "brain_open_items"]
prompts = ["training_weekly_review"]
"""

EVERY_SCOPE = " ".join([
    "training:read", "training:write",
    "brain:training:read", "brain:health:read",
    "brain:training:write", "brain:health:write",
])
CLAUDE_READ_SCOPES = ["training:read", "brain:training:read", "brain:health:read"]


@pytest.fixture(scope="module")
def backend(tmp_path_factory):
    key = new_key()
    proc, port = start_backend(tmp_path_factory.mktemp("backend"), key)
    yield key, port
    proc.stop()


def oauth_env(pepper: str) -> dict[str, str]:
    return {
        "GITHUB_CLIENT_ID": "example-client-id",
        "GITHUB_CLIENT_SECRET": secrets.token_urlsafe(16),
        "ALLOWED_GITHUB_USER_ID": str(ALLOWED_ID),
        "GATEWAY_TOKEN_PEPPER": pepper,
    }


@dataclass
class Gateway:
    http: httpx2.AsyncClient
    provider: object
    github: FakeGitHubIdentity
    pepper: str
    auth_db: Path
    config_path: Path

    @property
    def store(self) -> AuthStore:
        return self.provider.store


@asynccontextmanager
async def running_gateway(tmp_path, monkeypatch, backend, *, user_id: int = ALLOWED_ID,
                          config_suffix: str = PROFILE, extra_env: dict[str, str] | None = None):
    key, port = backend
    pepper = secrets.token_urlsafe(32)
    for name, value in {**oauth_env(pepper), "GATEWAY_KEY_TRAINING": key, **(extra_env or {})}.items():
        monkeypatch.setenv(name, value)
    config_path = tmp_path / "gateway.toml"
    config_path.write_text(config_text(port) + config_suffix, "utf-8")
    auth_db = tmp_path / "auth" / "auth.db"
    github = FakeGitHubIdentity(user_id)
    args = parse_args(["--config", str(config_path), "--public-url", PUBLIC_URL, "--auth-db", str(auth_db),
                       "--host", "0.0.0.0", "--port", "8080"])
    app, mode = await prepare(args, github=github)
    transport = httpx2.ASGITransport(app=app)
    async with mode.starlette.router.lifespan_context(mode.starlette):
        async with httpx2.AsyncClient(transport=transport, base_url=PUBLIC_URL) as http:
            yield Gateway(http, mode.provider, github, pepper, auth_db, config_path)


@pytest.fixture
async def gw(tmp_path, monkeypatch, backend):
    async with running_gateway(tmp_path, monkeypatch, backend) as gateway:
        yield gateway


# --- helpers ------------------------------------------------------------------

def pkce() -> tuple[str, str]:
    verifier = base64.urlsafe_b64encode(os.urandom(32)).rstrip(b"=").decode("ascii")
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode("ascii")
    return verifier, challenge


def register_client(gw: Gateway, scopes=("training:read", "training:write"), redirect: str = REDIRECT):
    client_id, secret = new_token(), new_token()
    gw.store.add_client(client_id, digest(gw.pepper, secret), [redirect], list(scopes), profile="claude")
    return client_id, secret


async def form_post(http: httpx2.AsyncClient, path: str, items, headers=None, **kwargs) -> httpx2.Response:
    pairs = list(items.items()) if hasattr(items, "items") else list(items)
    return await http.post(path, content=urlencode(pairs).encode("ascii"),
                           headers={"Content-Type": "application/x-www-form-urlencoded", **(headers or {})}, **kwargs)


async def authorize(gw: Gateway, client_id: str, challenge: str, scopes: str | None = "training:read",
                    resource: str = RESOURCE, redirect_uri: str = REDIRECT) -> httpx2.Response:
    params = {"response_type": "code", "client_id": client_id, "redirect_uri": redirect_uri,
              "code_challenge": challenge, "code_challenge_method": "S256", "resource": resource,
              "state": "client-state"}
    if scopes is not None:
        params["scope"] = scopes
    return await gw.http.get("/authorize", params=params)


async def github_state(gw: Gateway, client_id: str, challenge: str, scopes: str = "training:read") -> str:
    response = await authorize(gw, client_id, challenge, scopes)
    assert response.status_code in (302, 303), response.text
    return parse_qs(urlparse(response.headers["location"]).query)["state"][0]


async def consent(gw: Gateway, state: str, grant=None) -> str:
    callback = await gw.http.get("/oauth/github/callback", params={"state": state, "code": "gh-code-1"})
    assert callback.status_code == 200, callback.text
    pending = gw.store.get_pending_by_state(state)
    assert pending is not None and pending.consent_csrf
    grant = pending.scopes if grant is None else grant
    granted = await form_post(gw.http, f"/oauth/consent?request={pending.id}",
                              [("csrf", pending.consent_csrf)] + [("scope", s) for s in grant])
    assert granted.status_code in (302, 303), granted.text
    location = granted.headers["location"]
    assert location.startswith(REDIRECT)
    params = parse_qs(urlparse(location).query)
    assert params.get("state") == ["client-state"]
    return params["code"][0]


async def full_login(gw: Gateway, scopes: str = "training:read") -> dict:
    client_id, secret = register_client(gw)
    verifier, challenge = pkce()
    code = await consent(gw, await github_state(gw, client_id, challenge, scopes))
    response = await form_post(gw.http, "/token", {
        "grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT,
        "client_id": client_id, "client_secret": secret, "code_verifier": verifier,
    })
    assert response.status_code == 200, response.text
    return {**response.json(), "client_id": client_id, "client_secret": secret}


def refresh_body(tokens: dict, refresh_token: str) -> dict:
    return {"grant_type": "refresh_token", "refresh_token": refresh_token,
            "client_id": tokens["client_id"], "client_secret": tokens["client_secret"]}


async def mcp_status(gw: Gateway, token: str | None) -> int:
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return (await gw.http.post("/mcp", headers=headers, content=b"{}")).status_code


async def list_tools(gw: Gateway, token: str, mode: str = "auto") -> set[str]:
    http = httpx2.AsyncClient(transport=gw.http._transport, base_url=PUBLIC_URL,
                              headers={"Authorization": f"Bearer {token}"})
    async with http:
        transport = streamable_http_client(RESOURCE, http_client=http, terminate_on_close=False)
        async with Client(transport, mode=mode) as client:
            return {tool.name for tool in (await client.list_tools()).tools}


def text_values(db_path: Path):
    with closing(sqlite3.connect(db_path)) as conn:
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        for table in tables:
            for row in conn.execute(f'SELECT * FROM "{table}"'):
                yield from (v for v in row if isinstance(v, str))


def assert_not_stored(db_path: Path, values: list[str]) -> None:
    stored = list(text_values(db_path))
    for value in values:
        assert value and all(value not in s for s in stored)


def set_column(db: Path, table: str, column: str, value, where: str, key) -> None:
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(f"UPDATE {table} SET {column} = ? WHERE {where} = ?", (value, key))
        conn.commit()


# --- ADR 015 section 7 ----------------------------------------------------------

async def test_request_without_token_returns_401_with_resource_metadata(gw):
    response = await gw.http.post("/mcp", headers={"Content-Type": "application/json"}, content=b"{}")
    assert response.status_code == 401
    www = response.headers.get("www-authenticate", "")
    assert f'resource_metadata="{PUBLIC_URL}/.well-known/oauth-protected-resource/mcp"' in www
    for path in ("/.well-known/oauth-protected-resource/mcp", "/.well-known/oauth-protected-resource"):
        metadata = (await gw.http.get(path)).json()
        assert metadata["resource"] == RESOURCE
        assert [s.rstrip("/") for s in metadata["authorization_servers"]] == [PUBLIC_URL]


async def test_authorization_server_metadata_has_own_issuer_and_no_registration(gw):
    assert (await gw.http.post("/register", json={"redirect_uris": [REDIRECT]})).status_code == 404
    body = (await gw.http.get("/.well-known/oauth-authorization-server")).json()
    assert body["issuer"].rstrip("/") == PUBLIC_URL
    assert "registration_endpoint" not in body
    assert body.get("client_id_metadata_document_supported") in (None, False)
    assert body["revocation_endpoint"] == f"{PUBLIC_URL}/revoke"
    assert set(body["scopes_supported"]) == {"training:read", "training:write"}


async def test_github_receives_the_gateway_callback_explicitly(gw):
    await full_login(gw)
    assert gw.github.redirect_uris == [("authorize", CALLBACK), ("exchange", CALLBACK)]


async def test_real_github_client_sends_redirect_uri_in_both_steps():
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        if request.url.path == "/login/oauth/access_token":
            return httpx2.Response(200, json={"access_token": "gho_example"})
        return httpx2.Response(200, json={"id": ALLOWED_ID, "login": "someone"})

    http = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    github = HttpxGitHubIdentity("example-client-id", "example-secret", http=http)
    query = parse_qs(urlparse(github.authorization_url(state="s", redirect_uri=CALLBACK)).query)
    assert query["redirect_uri"] == [CALLBACK]
    token = await github.exchange_code(code="c", redirect_uri=CALLBACK)
    assert await github.fetch_user_id(token) == ALLOWED_ID
    assert parse_qs(seen[0].content.decode())["redirect_uri"] == [CALLBACK]
    with pytest.raises(ValueError):
        github.authorization_url(state="s", redirect_uri="")


async def test_wrong_github_account_is_denied(tmp_path, monkeypatch, backend):
    async with running_gateway(tmp_path, monkeypatch, backend, user_id=99999999) as gw:
        client_id, _ = register_client(gw)
        _, challenge = pkce()
        state = await github_state(gw, client_id, challenge)
        denied = await gw.http.get("/oauth/github/callback", params={"state": state, "code": "gh-other"})
    assert denied.status_code == 403
    assert "Access denied" in denied.text
    assert "99999999" not in denied.text and "gho_fake" not in denied.text


async def test_wrong_expired_or_reused_state_is_refused(gw):
    client_id, _ = register_client(gw)
    _, challenge = pkce()
    state = await github_state(gw, client_id, challenge)
    wrong = await gw.http.get("/oauth/github/callback", params={"state": "not-the-state", "code": "x"})
    assert wrong.status_code == 403

    set_column(gw.auth_db, "pending_requests", "created_at", 0, "github_state", state)
    expired = await gw.http.get("/oauth/github/callback", params={"state": state, "code": "x"})
    assert expired.status_code == 403

    fresh = await github_state(gw, client_id, challenge)
    first = await gw.http.get("/oauth/github/callback", params={"state": fresh, "code": "ok"})
    assert first.status_code == 200
    reused = await gw.http.get("/oauth/github/callback", params={"state": fresh, "code": "ok"})
    assert reused.status_code == 403


async def test_authorize_for_another_resource_is_refused(gw, auth_logs):
    client_id, _ = register_client(gw)
    _, challenge = pkce()
    response = await authorize(gw, client_id, challenge, resource=OTHER_RESOURCE)
    assert response.status_code in (302, 303)
    assert parse_qs(urlparse(response.headers["location"]).query)["error"] == ["invalid_target"]
    assert gw.github.redirect_uris == []
    blob = auth_logs.getvalue()
    assert f"{AUTHORIZE_DENIED} invalid_target" in blob
    assert "brain.example.invalid" not in blob and client_id not in blob


async def test_token_for_another_resource_is_refused(gw):
    tokens = await full_login(gw)
    assert await mcp_status(gw, tokens["access_token"]) != 401
    set_column(gw.auth_db, "access_tokens", "resource", OTHER_RESOURCE, "token_digest",
               digest(gw.pepper, tokens["access_token"]))
    assert await mcp_status(gw, tokens["access_token"]) == 401


async def test_token_from_another_authorization_server_is_refused(gw, tmp_path):
    # Another service (its own auth.db and pepper) issues a token for its own resource.
    other_pepper = secrets.token_urlsafe(32)
    other = AuthStore(tmp_path / "other" / "auth.db")
    token = new_token()
    other.save_access_token(TokenRow(token_digest=digest(other_pepper, token), client_id="c", scopes=["training:read"],
                                     expires_at=int(time.time()) + 3600, resource=OTHER_RESOURCE,
                                     subject=str(ALLOWED_ID), family_id="f", revoked=False))
    assert await mcp_status(gw, token) == 401


async def test_expired_token_is_refused(gw):
    tokens = await full_login(gw)
    set_column(gw.auth_db, "access_tokens", "expires_at", int(time.time()) - 10, "token_digest",
               digest(gw.pepper, tokens["access_token"]))
    assert await mcp_status(gw, tokens["access_token"]) == 401


async def test_refresh_does_not_store_tokens_in_plaintext(gw):
    tokens = await full_login(gw)
    pair = (await form_post(gw.http, "/token", refresh_body(tokens, tokens["refresh_token"]))).json()
    assert_not_stored(gw.auth_db, [tokens["access_token"], tokens["refresh_token"], pair["access_token"],
                                   pair["refresh_token"], tokens["client_secret"]])


async def test_refresh_reuse_within_grace_issues_a_new_working_pair(gw):
    tokens = await full_login(gw)
    body = refresh_body(tokens, tokens["refresh_token"])
    first = await form_post(gw.http, "/token", body)
    second = await form_post(gw.http, "/token", body)
    assert first.status_code == second.status_code == 200
    pair, other = first.json(), second.json()
    assert other["access_token"] != pair["access_token"] and other["refresh_token"] != pair["refresh_token"]
    assert await mcp_status(gw, pair["access_token"]) != 401
    assert await mcp_status(gw, other["access_token"]) != 401


async def test_refresh_reuse_after_grace_revokes_the_family(gw):
    tokens = await full_login(gw)
    body = refresh_body(tokens, tokens["refresh_token"])
    pair = (await form_post(gw.http, "/token", body)).json()
    other = (await form_post(gw.http, "/token", body)).json()
    set_column(gw.auth_db, "refresh_graces", "rotated_at", int(time.time()) - (REUSE_GRACE_SECONDS + 5),
               "old_digest", digest(gw.pepper, tokens["refresh_token"]))
    assert (await form_post(gw.http, "/token", body)).status_code == 400
    for refresh in (pair["refresh_token"], other["refresh_token"]):
        assert (await form_post(gw.http, "/token", refresh_body(tokens, refresh))).status_code == 400
    assert await mcp_status(gw, pair["access_token"]) == 401
    assert await mcp_status(gw, other["access_token"]) == 401


async def test_expired_grace_rows_are_deleted_on_next_rotation(gw):
    tokens = await full_login(gw)
    pair = (await form_post(gw.http, "/token", refresh_body(tokens, tokens["refresh_token"]))).json()
    old = digest(gw.pepper, tokens["refresh_token"])
    set_column(gw.auth_db, "refresh_graces", "rotated_at", int(time.time()) - (REUSE_GRACE_SECONDS + 5),
               "old_digest", old)
    assert (await form_post(gw.http, "/token", refresh_body(tokens, pair["refresh_token"]))).status_code == 200
    with closing(sqlite3.connect(gw.auth_db)) as conn:
        assert conn.execute("SELECT 1 FROM refresh_graces WHERE old_digest = ?", (old,)).fetchone() is None
        assert conn.execute("SELECT COUNT(*) FROM refresh_graces").fetchone()[0] == 1


def test_try_rotate_refresh_claims_a_token_once(tmp_path):
    store = AuthStore(tmp_path / "auth.db")
    token_digest = digest("example-pepper", "refresh-placeholder")
    store.save_refresh_token(TokenRow(token_digest=token_digest, client_id="c", scopes=["training:read"],
                                      expires_at=int(time.time()) + 60, resource=RESOURCE, subject="1",
                                      family_id="family-1", revoked=False))
    assert store.try_rotate_refresh(token_digest, "family-1") is True
    assert store.try_rotate_refresh(token_digest, "family-1") is False
    assert store.get_refresh_token(token_digest).revoked is True


async def test_revocation_endpoint_revokes_the_family(gw):
    tokens = await full_login(gw)
    response = await form_post(gw.http, "/revoke", {"token": tokens["refresh_token"],
                                                    "client_id": tokens["client_id"],
                                                    "client_secret": tokens["client_secret"]})
    assert response.status_code == 200, response.text
    assert await mcp_status(gw, tokens["access_token"]) == 401
    assert (await form_post(gw.http, "/token", refresh_body(tokens, tokens["refresh_token"]))).status_code == 400


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_scope_narrows_what_the_token_sees(gw, mode):
    read = await full_login(gw, "training:read")
    assert await list_tools(gw, read["access_token"], mode) == ALLOWED_TOOLS

    # A token without the backend's tool scope sees nothing of that backend.
    write_only = new_token()
    gw.store.save_access_token(TokenRow(token_digest=digest(gw.pepper, write_only), client_id=read["client_id"],
                                        scopes=["training:write"], expires_at=int(time.time()) + 3600,
                                        resource=RESOURCE, subject=str(ALLOWED_ID), family_id="f2", revoked=False))
    assert await list_tools(gw, write_only, mode) == set()

    # Lowering the client's maximum applies to tokens already issued.
    gw.store.set_client_scopes(read["client_id"], ["training:write"])
    assert await list_tools(gw, read["access_token"], mode) == set()


async def test_calls_reach_the_backend_with_the_token_scopes(gw):
    tokens = await full_login(gw, "training:read")
    http = httpx2.AsyncClient(transport=gw.http._transport, base_url=PUBLIC_URL,
                              headers={"Authorization": f"Bearer {tokens['access_token']}"})
    async with http:
        transport = streamable_http_client(RESOURCE, http_client=http, terminate_on_close=False)
        async with Client(transport) as client:
            result = await client.call_tool("training_exercise_progression", {"exercise": "ZEBRAMARKER"})
            assert "ZEBRAMARKER" in result.content[0].text
            assert "## Backend: training" in (client.instructions or "")
            with pytest.raises(MCPError, match="Unknown tool"):
                await client.call_tool("training_weekly_cardio", {})


async def test_redirect_uri_other_than_registered_is_refused(gw, auth_logs):
    client_id, _ = register_client(gw)
    _, challenge = pkce()
    response = await authorize(gw, client_id, challenge, redirect_uri="https://attacker.example.invalid/callback")
    assert response.status_code == 400
    assert "attacker" not in (response.headers.get("location") or "")
    blob = auth_logs.getvalue()
    assert blob.count(f"{AUTHORIZE_DENIED} invalid_request") == 1
    assert "attacker.example.invalid" not in blob and client_id not in blob


async def test_unknown_client_id_is_refused(gw, auth_logs):
    _, challenge = pkce()
    assert (await authorize(gw, "does-not-exist", challenge)).status_code == 400
    blob = auth_logs.getvalue()
    assert f"{CLIENT_UNKNOWN} denied" in blob
    assert "does-not-exist" not in blob


async def test_request_wider_than_the_client_maximum_is_narrowed(gw, auth_logs):
    """A client that asks for the whole vocabulary is granted its own maximum."""
    client_id, secret = register_client(gw, scopes=("training:read",))
    verifier, challenge = pkce()
    response = await authorize(gw, client_id, challenge, scopes="training:read training:write")
    assert response.status_code in (302, 303), response.text
    query = parse_qs(urlparse(response.headers["location"]).query)
    assert "error" not in query
    state = query["state"][0]
    page = await gw.http.get("/oauth/github/callback", params={"state": state, "code": "gh-code-1"})
    assert page.status_code == 200, page.text
    assert page.text.count('type="checkbox"') == 1
    assert 'value="training:read"' in page.text and 'value="training:write"' not in page.text
    pending = gw.store.get_pending_by_state(state)
    assert pending is not None and pending.scopes == ["training:read"]
    granted = await form_post(gw.http, f"/oauth/consent?request={pending.id}",
                              [("csrf", pending.consent_csrf), ("scope", "training:read")])
    assert granted.status_code in (302, 303), granted.text
    code = parse_qs(urlparse(granted.headers["location"]).query)["code"][0]
    token = await form_post(gw.http, "/token", {
        "grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT,
        "client_id": client_id, "client_secret": secret, "code_verifier": verifier,
    })
    assert token.status_code == 200, token.text
    assert token.json()["scope"] == "training:read"
    lines = [line for line in auth_logs.getvalue().splitlines() if line]
    assert all(AUTH_LINE.fullmatch(line) for line in lines), lines
    assert any(line.endswith(f"{AUTHORIZE_SCOPE_NARROWED} ok") for line in lines)
    blob = auth_logs.getvalue()
    for hidden in (client_id, secret, state, "training:read", "training:write", "client-state", code):
        assert hidden not in blob


async def test_claude_request_for_every_scope_narrows_to_training_and_brain_reads(
    tmp_path, monkeypatch, backend, auth_logs,
):
    """Claude asks for every scope in scopes_supported. The client's maximum wins.

    The maximum here is training:read plus the two brain read scopes. Write scopes
    of either backend are known, requested, and not granted. The brain URL is
    fictional: only training discovery hits the real process.
    """
    original = BackendClient.discover

    async def discover(self, request_id: str):
        if self.config.name != "brain":
            return await original(self, request_id)
        tools = [
            types.Tool(name=name, description="fictional", input_schema={"type": "object"})
            for name in ("search", "read_entry", "open_items")
        ]
        return BackendSnapshot(instructions="Fictional brain records.", tools=tools)

    monkeypatch.setattr(BackendClient, "discover", discover)
    async with running_gateway(
        tmp_path, monkeypatch, backend, config_suffix=BRAIN_AND_CLAUDE,
        extra_env={"GATEWAY_KEY_BRAIN": new_key()},
    ) as gw:
        metadata = (await gw.http.get("/.well-known/oauth-authorization-server")).json()
        assert set(metadata["scopes_supported"]) == set(EVERY_SCOPE.split())
        client_id, secret = register_client(gw, scopes=tuple(CLAUDE_READ_SCOPES))
        verifier, challenge = pkce()
        response = await authorize(gw, client_id, challenge, scopes=EVERY_SCOPE)
        assert response.status_code in (302, 303), response.text
        query = parse_qs(urlparse(response.headers["location"]).query)
        assert "error" not in query
        state = query["state"][0]
        page = await gw.http.get("/oauth/github/callback", params={"state": state, "code": "gh-code-1"})
        assert page.status_code == 200, page.text
        assert page.text.count('type="checkbox"') == 3
        for granted_scope in CLAUDE_READ_SCOPES:
            assert f'value="{granted_scope}"' in page.text
        for refused in ("training:write", "brain:training:write", "brain:health:write"):
            assert f'value="{refused}"' not in page.text
        pending = gw.store.get_pending_by_state(state)
        assert pending is not None and pending.scopes == CLAUDE_READ_SCOPES
        granted = await form_post(gw.http, f"/oauth/consent?request={pending.id}",
                                  [("csrf", pending.consent_csrf)]
                                  + [("scope", scope) for scope in CLAUDE_READ_SCOPES])
        assert granted.status_code in (302, 303), granted.text
        code = parse_qs(urlparse(granted.headers["location"]).query)["code"][0]
        token = await form_post(gw.http, "/token", {
            "grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT,
            "client_id": client_id, "client_secret": secret, "code_verifier": verifier,
        })
        assert token.status_code == 200, token.text
        assert token.json()["scope"] == " ".join(CLAUDE_READ_SCOPES)
        lines = [line for line in auth_logs.getvalue().splitlines() if line]
        assert all(AUTH_LINE.fullmatch(line) for line in lines), lines
        assert any(line.endswith(f"{AUTHORIZE_SCOPE_NARROWED} ok") for line in lines)
        blob = auth_logs.getvalue()
        for hidden in (client_id, secret, state, code, *EVERY_SCOPE.split()):
            assert hidden not in blob


async def test_request_within_the_client_maximum_is_not_logged_as_narrowed(gw, auth_logs):
    client_id, _ = register_client(gw, scopes=("training:read",))
    _, challenge = pkce()
    response = await authorize(gw, client_id, challenge, scopes="training:read")
    assert response.status_code in (302, 303), response.text
    assert "error" not in parse_qs(urlparse(response.headers["location"]).query)
    assert AUTHORIZE_SCOPE_NARROWED not in auth_logs.getvalue()


async def test_scope_outside_the_client_maximum_is_refused(gw, auth_logs):
    client_id, _ = register_client(gw, scopes=("training:read",))
    _, challenge = pkce()
    response = await authorize(gw, client_id, challenge, scopes="training:write")
    assert parse_qs(urlparse(response.headers["location"]).query)["error"] == ["invalid_scope"]
    assert gw.github.redirect_uris == []
    blob = auth_logs.getvalue()
    assert f"{AUTHORIZE_DENIED} invalid_scope" in blob
    assert "training:write" not in blob and client_id not in blob


async def test_unknown_scope_is_refused(gw, auth_logs):
    client_id, _ = register_client(gw, scopes=("training:read", "training:write"))
    _, challenge = pkce()
    response = await authorize(gw, client_id, challenge, scopes="not-a-scope")
    assert parse_qs(urlparse(response.headers["location"]).query)["error"] == ["invalid_scope"]
    mixed = await authorize(gw, client_id, challenge, scopes="training:read not-a-scope")
    assert parse_qs(urlparse(mixed.headers["location"]).query)["error"] == ["invalid_scope"]
    assert gw.github.redirect_uris == []
    blob = auth_logs.getvalue()
    assert f"{AUTHORIZE_DENIED} invalid_scope" in blob
    assert "not-a-scope" not in blob and "training:read" not in blob and client_id not in blob


async def test_missing_scope_parameter_offers_the_client_maximum_unticked(gw, auth_logs):
    client_id, _ = register_client(gw)
    _, challenge = pkce()
    response = await authorize(gw, client_id, challenge, scopes=None)
    state = parse_qs(urlparse(response.headers["location"]).query)["state"][0]
    page = await gw.http.get("/oauth/github/callback", params={"state": state, "code": "c"})
    assert page.status_code == 200
    assert page.text.count('type="checkbox"') == 2 and "checked" not in page.text
    assert AUTHORIZE_SCOPE_NARROWED not in auth_logs.getvalue()


async def test_consent_page_lists_backends_and_scopes(gw):
    client_id, _ = register_client(gw)
    _, challenge = pkce()
    state = await github_state(gw, client_id, challenge, "training:read training:write")
    page = await gw.http.get("/oauth/github/callback", params={"state": state, "code": "c"})
    assert "Backend: training" in page.text
    assert "<code>training:read</code>" in page.text and "<code>training:write</code>" in page.text
    assert "Client: claude" in page.text and client_id not in page.text


async def test_wrong_csrf_is_refused(gw):
    client_id, _ = register_client(gw)
    _, challenge = pkce()
    state = await github_state(gw, client_id, challenge)
    assert (await gw.http.get("/oauth/github/callback", params={"state": state, "code": "c"})).status_code == 200
    pending = gw.store.get_pending_by_state(state)
    refused = await form_post(gw.http, f"/oauth/consent?request={pending.id}",
                              [("csrf", "not-the-csrf"), ("scope", "training:read")])
    assert refused.status_code == 403 and "location" not in refused.headers
    assert gw.store.get_pending(pending.id) is not None


@pytest.mark.parametrize("grant", [[], ["training:write"]])
async def test_consent_without_scope_or_write_without_read_issues_no_code(gw, grant):
    client_id, _ = register_client(gw)
    _, challenge = pkce()
    state = await github_state(gw, client_id, challenge, "training:read training:write")
    assert (await gw.http.get("/oauth/github/callback", params={"state": state, "code": "c"})).status_code == 200
    pending = gw.store.get_pending_by_state(state)
    refused = await form_post(gw.http, f"/oauth/consent?request={pending.id}",
                              [("csrf", pending.consent_csrf)] + [("scope", s) for s in grant])
    assert refused.status_code == 403
    assert gw.store.get_pending(pending.id) is not None


async def test_auth_pages_send_security_headers(gw):
    denied = await gw.http.get("/oauth/github/callback", params={"state": "missing", "code": "x"})
    client_id, _ = register_client(gw)
    _, challenge = pkce()
    state = await github_state(gw, client_id, challenge)
    page = await gw.http.get("/oauth/github/callback", params={"state": state, "code": "c"})
    for response in (denied, page):
        assert response.headers["x-frame-options"] == "DENY"
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["referrer-policy"] == "no-referrer"
        assert response.headers["x-content-type-options"] == "nosniff"
    assert "form-action 'self';" in denied.headers["content-security-policy"]
    assert "form-action 'self' https://claude.ai;" in page.headers["content-security-policy"]


def test_safe_form_action_origin():
    assert safe_form_action_origin("https://claude.ai/api/mcp/auth_callback?x=y#z") == "https://claude.ai"
    assert safe_form_action_origin("http://localhost:8787/cb") == "http://localhost:8787"
    assert safe_form_action_origin("http://example.com/cb") is None
    assert safe_form_action_origin("https://user:pass@claude.ai/cb") is None


async def test_rate_limit_on_token_endpoint(gw):
    statuses = [(await form_post(gw.http, "/token", {"grant_type": "refresh_token"})).status_code for _ in range(61)]
    assert statuses[-1] == 429 and 429 not in statuses[:60]


# --- start-up ---------------------------------------------------------------------

def test_oauth_settings_are_required_and_named_without_values():
    missing = missing_auth_settings(public_url=None, auth_db=None, env={})
    assert missing == ["GITHUB_CLIENT_ID", "GITHUB_CLIENT_SECRET", "ALLOWED_GITHUB_USER_ID",
                       "GATEWAY_TOKEN_PEPPER", "--public-url", "--auth-db"]


@pytest.mark.parametrize("change, message", [
    ({"ALLOWED_GITHUB_USER_ID": "someone"}, "numeric"),
    ({"GATEWAY_TOKEN_PEPPER": "short"}, "at least 32"),
])
def test_bad_oauth_settings_are_refused(tmp_path, change, message):
    env = {**oauth_env(secrets.token_urlsafe(32)), **change}
    with pytest.raises(ValueError, match=message):
        load_auth_config(public_url=PUBLIC_URL, auth_db=tmp_path / "auth.db", env=env)


@pytest.mark.parametrize("url", ["http://gateway.example.invalid", "https://gateway.example.invalid/mcp", ""])
def test_public_url_must_be_https_without_path(tmp_path, url):
    env = oauth_env(secrets.token_urlsafe(32))
    with pytest.raises(ValueError):
        load_auth_config(public_url=url, auth_db=tmp_path / "auth.db", env=env)


async def test_oauth_mode_refuses_to_start_without_settings(tmp_path, monkeypatch, backend):
    for name in oauth_env("x"):
        monkeypatch.delenv(name, raising=False)
    config = tmp_path / "gateway.toml"
    config.write_text(config_text(backend[1]) + PROFILE, "utf-8")
    args = parse_args(["--config", str(config), "--public-url", PUBLIC_URL, "--auth-db", str(tmp_path / "a.db")])
    with pytest.raises(StartupRefused, match="GATEWAY_TOKEN_PEPPER"):
        await prepare(args)


# --- logs ---------------------------------------------------------------------------

AUTH_LINE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z (auth\.[a-z_.]+) ([a-z_]+)$")


@pytest.fixture
def auth_logs():
    stream = io.StringIO()
    log = logging.getLogger(LOGGER_NAME)
    saved = (list(log.handlers), log.level, log.propagate)
    log.handlers.clear()
    configure_auth_logging(stream=stream)
    yield stream
    for handler in list(log.handlers):
        log.removeHandler(handler)
    log.handlers[:], log.level, log.propagate = saved[0], saved[1], saved[2]


async def test_auth_logs_hold_event_names_only(gw, auth_logs):
    tokens = await full_login(gw)
    await gw.http.get("/oauth/github/callback", params={"state": "canary-state-QUOKKA", "code": "canary-code-ZEBRA"})
    await form_post(gw.http, "/token", refresh_body(tokens, tokens["refresh_token"]))
    lines = [line for line in auth_logs.getvalue().splitlines() if line]
    assert all(AUTH_LINE.fullmatch(line) for line in lines), lines
    events = [AUTH_LINE.fullmatch(line).groups() for line in lines]
    assert (LOGIN_OK, "ok") in events and (LOGIN_DENIED, "denied") in events
    blob = auth_logs.getvalue()
    for secret in (tokens["access_token"], tokens["refresh_token"], tokens["client_id"], tokens["client_secret"],
                   "QUOKKA", "ZEBRA", "gho_fake", gw.pepper, *gw.github.discarded_tokens):
        assert secret not in blob


# --- command line --------------------------------------------------------------------

def test_create_client_set_scopes_and_revoke_all(tmp_path, capsys, backend):
    pepper = secrets.token_urlsafe(32)
    env = {"GATEWAY_TOKEN_PEPPER": pepper}
    config = tmp_path / "gateway.toml"
    config.write_text(config_text(backend[1]) + PROFILE, "utf-8")
    auth_db = tmp_path / "auth.db"
    base = ["--config", str(config), "--auth-db", str(auth_db)]

    assert run_auth_command(["create-client", *base, "--client", "claude", "--max-scopes", "training:read"], env) == 0
    out = capsys.readouterr().out
    client_id = next(line for line in out.splitlines() if line.startswith("client_id:")).split(":", 1)[1].strip()
    secret = next(line for line in out.splitlines() if line.startswith("client_secret:")).split(":", 1)[1].strip()
    row = AuthStore(auth_db).get_client(client_id)
    assert row.profile == "claude" and row.redirect_uris == [REDIRECT] and row.max_scopes == ["training:read"]
    assert row.secret_digest == digest(pepper, secret)
    assert secret not in auth_db.read_bytes().decode("latin-1")

    # Refusals: unknown profile, unknown scope, write without read, beyond the profile.
    assert run_auth_command(["create-client", *base, "--client", "nobody"], env) == 1
    assert run_auth_command(["create-client", *base, "--client", "claude", "--max-scopes", "brain:x:read"], env) == 1
    assert run_auth_command(["create-client", *base, "--client", "claude", "--max-scopes", "training:write"], env) == 1
    assert run_auth_command(["create-client", *base, "--client", "local-dev", "--max-scopes",
                             "training:read,training:write"], env) == 1
    assert run_auth_command(["create-client", *base, "--client", "claude"], {}) == 1  # no pepper

    capsys.readouterr()
    assert run_auth_command(["set-scopes", *base, "--client-id", client_id, "--max-scopes",
                             "training:read,training:write"], env) == 0
    assert capsys.readouterr().out.strip() == "ok"
    assert AuthStore(auth_db).get_client(client_id).max_scopes == ["training:read", "training:write"]
    assert run_auth_command(["set-scopes", *base, "--client-id", "nope", "--max-scopes", "training:read"], env) == 1

    assert run_auth_command(["revoke-all", "--auth-db", str(auth_db)], env) == 0


# --- review round 1 (PR 3) -------------------------------------------------------------

def basic_header(client_id: str, secret: str) -> dict[str, str]:
    raw = f"{client_id}:{secret}".encode()
    return {"Authorization": "Basic " + base64.b64encode(raw).decode("ascii")}


async def test_metadata_auth_methods_all_work_at_token(gw):
    """M3: both advertised client authentication methods are accepted at /token and /revoke."""
    body = (await gw.http.get("/.well-known/oauth-authorization-server")).json()
    assert set(body["token_endpoint_auth_methods_supported"]) == {"client_secret_post", "client_secret_basic"}
    client_id, secret = register_client(gw)
    verifier, challenge = pkce()
    code = await consent(gw, await github_state(gw, client_id, challenge))
    exchange = {"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT,
                "code_verifier": verifier}
    response = await form_post(gw.http, "/token", exchange, headers=basic_header(client_id, secret))
    assert response.status_code == 200, response.text
    tokens = response.json()
    refreshed = await form_post(gw.http, "/token", {"grant_type": "refresh_token",
                                                    "refresh_token": tokens["refresh_token"]},
                                headers=basic_header(client_id, secret))
    assert refreshed.status_code == 200, refreshed.text
    revoked = await form_post(gw.http, "/revoke", {"token": refreshed.json()["refresh_token"]},
                              headers=basic_header(client_id, secret))
    assert revoked.status_code == 200, revoked.text
    assert await mcp_status(gw, refreshed.json()["access_token"]) == 401


async def test_basic_auth_mistakes_are_invalid_client(gw):
    tokens = await full_login(gw)
    client_id, secret = tokens["client_id"], tokens["client_secret"]
    refresh = {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]}
    cases = [
        ({**refresh, "client_id": "another-client"}, basic_header(client_id, secret)),  # ids differ
        ({**refresh, "client_secret": secret}, basic_header(client_id, secret)),  # two methods
        (refresh, basic_header(client_id, "wrong-secret")),
        (refresh, {"Authorization": "Basic not-base64!"}),
    ]
    for body, headers in cases:
        response = await form_post(gw.http, "/token", body, headers=headers)
        assert response.status_code == 401 and response.json()["error"] == "invalid_client", response.text
    # The token survived every refused attempt.
    assert (await form_post(gw.http, "/token", refresh_body(tokens, tokens["refresh_token"]))).status_code == 200


async def test_client_auth_endpoints_take_only_small_urlencoded_forms(gw):
    """B8: a non-form body or one over 16 KiB is refused before the SDK parses it."""
    json_body = await gw.http.post("/token", json={"grant_type": "refresh_token"})
    assert json_body.status_code == 400
    big = await form_post(gw.http, "/token", {"grant_type": "refresh_token", "pad": "x" * (17 * 1024)})
    assert big.status_code == 413


async def test_anonymous_token_flood_does_not_block_the_owner_refresh(gw):
    """M2: requests without the client's secret share one bucket; the owner keeps its own."""
    tokens = await full_login(gw)
    flood = [{"grant_type": "refresh_token", "refresh_token": "x", "client_id": f"random-{i}",
              "client_secret": "x"} for i in range(10)]
    # Knows the client id (not a secret), not the secret: enough requests to fill any one bucket.
    flood += [{"grant_type": "refresh_token", "refresh_token": "x", "client_id": tokens["client_id"],
               "client_secret": "guessed"} for _ in range(61)]
    statuses = [(await form_post(gw.http, "/token", body)).status_code for body in flood]
    assert statuses[-1] == 429
    response = await form_post(gw.http, "/token", refresh_body(tokens, tokens["refresh_token"]))
    assert response.status_code == 200, response.text


async def test_rate_limit_keys_anonymous_routes_by_the_forwarded_address():
    """M2: behind the proxy, uvicorn rewrites the client address from X-Forwarded-For (trusted peers only)."""
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    from mcp_gateway.auth.middleware import RateLimitMiddleware

    async def ok(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    limited = RateLimitMiddleware(ok, max_requests=2)
    app = ProxyHeadersMiddleware(limited, trusted_hosts="10.0.0.0/8")
    transport = httpx2.ASGITransport(app=app, client=("10.0.0.2", 1234))
    async with httpx2.AsyncClient(transport=transport, base_url=PUBLIC_URL) as http:
        def get(address):
            return http.get("/authorize", headers={"X-Forwarded-For": address})
        assert [(await get("192.0.2.1")).status_code for _ in range(3)] == [200, 200, 429]
        assert (await get("192.0.2.2")).status_code == 200  # another client, its own bucket


def test_forwarded_addresses_reach_uvicorn_only_in_oauth_mode():
    from mcp_gateway.cli import Mode, server_options

    args = parse_args(["--config", "x.toml", "--public-url", PUBLIC_URL, "--auth-db", "a.db",
                       "--forwarded-allow-ips", "172.18.0.0/16"])
    oauth = server_options(args, Mode(name="oauth"))
    assert oauth["proxy_headers"] is True and oauth["forwarded_allow_ips"] == "172.18.0.0/16"
    plain = server_options(parse_args(["--config", "x.toml", "--public-url", PUBLIC_URL, "--auth-db", "a.db"]),
                           Mode(name="oauth"))
    assert plain["proxy_headers"] is False


async def test_reused_authorization_code_revokes_the_tokens_it_issued(gw, auth_logs):
    """B2 (RFC 6749 §4.1.2): a second use of a code revokes the family the first use started."""
    client_id, secret = register_client(gw)
    verifier, challenge = pkce()
    code = await consent(gw, await github_state(gw, client_id, challenge))
    exchange = {"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT,
                "client_id": client_id, "client_secret": secret, "code_verifier": verifier}
    tokens = (await form_post(gw.http, "/token", exchange)).json()
    assert await mcp_status(gw, tokens["access_token"]) != 401
    assert (await form_post(gw.http, "/token", exchange)).status_code == 400
    assert await mcp_status(gw, tokens["access_token"]) == 401
    refresh = {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"],
               "client_id": client_id, "client_secret": secret}
    assert (await form_post(gw.http, "/token", refresh)).status_code == 400
    assert "auth.code.reuse_revoked" in auth_logs.getvalue()


async def test_two_consent_posts_issue_one_code(gw):
    """B3: the pending request is claimed atomically; a replayed consent post is denied."""
    client_id, _ = register_client(gw)
    _, challenge = pkce()
    state = await github_state(gw, client_id, challenge)
    await gw.http.get("/oauth/github/callback", params={"state": state, "code": "gh-code-1"})
    pending = gw.store.get_pending_by_state(state)
    form = [("csrf", pending.consent_csrf), ("scope", "training:read")]
    first = await form_post(gw.http, f"/oauth/consent?request={pending.id}", form)
    second = await form_post(gw.http, f"/oauth/consent?request={pending.id}", form)
    assert first.status_code == 302 and "code=" in first.headers["location"]
    assert second.status_code != 302
    assert gw.store.claim_pending(pending.id) is False


async def test_github_token_is_revoked_after_the_login(gw):
    """B5: the GitHub token is only needed to read the user id; it is deleted at GitHub afterwards."""
    await full_login(gw)
    assert gw.github.revoked_tokens and gw.github.revoked_tokens == gw.github.discarded_tokens


async def test_real_github_client_deletes_the_token_and_ignores_failures():
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(204)

    github = HttpxGitHubIdentity("example-client-id", "example-secret",
                                 http=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)))
    await github.revoke_token("gho_example")
    assert seen[0].method == "DELETE"
    assert seen[0].url.path == "/applications/example-client-id/token"
    assert seen[0].headers["authorization"].startswith("Basic ")
    assert b"gho_example" in seen[0].content

    def broken(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("offline")

    offline = HttpxGitHubIdentity("example-client-id", "example-secret",
                                  http=httpx2.AsyncClient(transport=httpx2.MockTransport(broken)))
    await offline.revoke_token("gho_example")  # no exception


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_new_auth_database_is_private_to_its_owner(tmp_path):
    """B7: auth.db holds digests only, but still 0600."""
    path = tmp_path / "auth" / "auth.db"
    AuthStore(path)
    assert path.stat().st_mode & 0o777 == 0o600


def test_purge_expired_deletes_old_rows_only(tmp_path):
    """B7: expired tokens and codes do not pile up; live ones stay."""
    store = AuthStore(tmp_path / "auth.db")
    now = int(time.time())
    for name, expires in (("old", now - 10), ("live", now + 600)):
        store.save_refresh_token(TokenRow(token_digest=name, client_id="c", scopes=["training:read"],
                                          expires_at=expires, resource=RESOURCE, subject="1",
                                          family_id="f", revoked=False))
    store.purge_expired(now)
    assert store.get_refresh_token("old") is None
    assert store.get_refresh_token("live") is not None


async def test_offline_access_is_not_advertised(gw):
    """B10: Claude adds offline_access only when it is in scopes_supported; refresh works without it."""
    body = (await gw.http.get("/.well-known/oauth-authorization-server")).json()
    assert "offline_access" not in body["scopes_supported"]
    tokens = await full_login(gw)
    assert tokens.get("refresh_token")


@pytest.mark.parametrize("command", [["revoke-all"], ["set-scopes", "--client-id", "x", "--max-scopes",
                                                      "training:read"]])
def test_admin_commands_on_a_wrong_path_change_nothing(tmp_path, capsys, backend, command):
    """M1: a typo in --auth-db fails and creates no empty database that would hide the mistake."""
    config = tmp_path / "gateway.toml"
    config.write_text(config_text(backend[1]) + PROFILE, "utf-8")
    missing = tmp_path / "typo" / "auth.db"
    argv = [command[0], "--auth-db", str(missing), *command[1:]]
    if command[0] == "set-scopes":
        argv += ["--config", str(config)]
    assert run_auth_command(argv, {"GATEWAY_TOKEN_PEPPER": "p" * 40}) == 1
    assert "nothing was changed" in capsys.readouterr().err
    assert not missing.exists() and not missing.parent.exists()


def test_auth_db_from_round_one_is_migrated(tmp_path):
    """R2-1: a database created before authorization_codes.family_id gains the column on start."""
    path = tmp_path / "auth.db"
    store = AuthStore(path)
    with closing(sqlite3.connect(path)) as conn:  # rebuild the table as the first version created it
        conn.executescript(
            "DROP TABLE authorization_codes;"
            "CREATE TABLE authorization_codes (code_digest TEXT PRIMARY KEY, client_id TEXT NOT NULL,"
            " scopes TEXT NOT NULL, expires_at INTEGER NOT NULL, code_challenge TEXT NOT NULL,"
            " redirect_uri TEXT NOT NULL, redirect_uri_provided_explicitly INTEGER NOT NULL, resource TEXT,"
            " subject TEXT, consumed INTEGER NOT NULL DEFAULT 0);"
            "INSERT INTO authorization_codes VALUES ('old-code', 'c', '[]', 9999999999, 'x', 'r', 1, NULL, '1', 0);")
    del store
    store = AuthStore(path)
    assert store.consume_auth_code("old-code", "family-1") is True
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT family_id FROM authorization_codes").fetchone()[0] == "family-1"
    AuthStore(path)  # a second start does not try to add the column again


@pytest.mark.parametrize("argv", [
    ["--config", "x.toml", "--private-no", "--private-cl", "claude"],
    ["--config", "x.toml", "--insecure-dev", "--dev-client", "claude"],
])
def test_flags_are_not_abbreviated(argv, capsys):
    """R2-2: an abbreviation would start a mode the deploy check does not recognize."""
    with pytest.raises(SystemExit):
        parse_args(argv)


def test_auth_subcommand_flags_are_not_abbreviated(tmp_path, capsys):
    with pytest.raises(SystemExit):
        run_auth_command(["revoke-all", "--auth", str(tmp_path / "auth.db")], {})
    assert not (tmp_path / "auth.db").exists()


async def test_the_state_of_the_backends_needs_no_token_and_names_none(gw):
    answer = await gw.http.get("/health/services")
    assert (answer.status_code, answer.json()) == (200, {"status": "ok", "affected": 0})


@pytest.mark.parametrize("up_at_start", [True, False])
async def test_a_backend_that_falls_and_comes_back_is_seen_through_oauth(tmp_path, monkeypatch, backend, up_at_start):
    """The public mode has its own wiring: the background checks run, and a token reads the current catalog."""
    monkeypatch.setattr(services, "ACTIVE_SECONDS", 0.1)
    monkeypatch.setattr(services, "RETRY_SECONDS", 0.1)
    up, original = up_at_start, BackendClient.discover

    async def discover(self, request_id: str):
        if not up:
            raise BackendFailure("training")
        return await original(self, request_id)

    monkeypatch.setattr(BackendClient, "discover", discover)
    async with running_gateway(tmp_path, monkeypatch, backend) as gw:
        token = (await full_login(gw))["access_token"]

        async def look() -> tuple[str, dict[str, str], str]:
            """Instructions, tools and the answer of the notice tool, for a new client with the same token."""
            http = httpx2.AsyncClient(transport=gw.http._transport, base_url=PUBLIC_URL,
                                      headers={"Authorization": f"Bearer {token}"})
            async with http:
                transport = streamable_http_client(RESOURCE, http_client=http, terminate_on_close=False)
                async with Client(transport, mode="auto") as client:
                    tools = {tool.name: tool.description for tool in (await client.list_tools()).tools}
                    answer = await client.call_tool("training_constraints", {})
                    return client.instructions, tools, answer.content[0].text

        async def wait_for_status(status: int) -> None:
            with anyio.fail_after(20):
                while (await gw.http.get("/health/services")).status_code != status:
                    await anyio.sleep(0.05)

        seen_before = up_at_start
        for up in ([True, False, True] if up_at_start else [False, True, False]):
            await wait_for_status(200 if up else 503)
            instructions, tools, answer = await look()
            assert (NOTICE in instructions) is not up
            assert ("Fictional training data. Before planning" in instructions) is up
            assert tools["training_constraints"].startswith(NOTICE) is not up
            assert ("training_cycle_state" in tools) is (up or seen_before)  # the last list stays after a fall
            if up:
                assert answer.startswith("Fictional restriction: ")
            seen_before = seen_before or up
