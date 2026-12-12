"""Loopback redirect URIs for local agents, enabled per client (ADR 008, RFC 8252 §7.3).

Reuses the in-process gateway of test_oauth: fictional hosts, fake GitHub, secrets made at test time.
"""

from __future__ import annotations

import secrets
import sqlite3
from contextlib import closing
from urllib.parse import parse_qs, urlencode, urlparse

import pytest
from pydantic import AnyUrl

from conftest import config_text
from test_oauth import (  # noqa: F401  (fixtures: backend, gw, auth_logs)
    PROFILE,
    REDIRECT,
    RESOURCE,
    auth_logs,
    backend,
    form_post,
    gw,
    pkce,
    register_client,
)
from mcp_gateway.auth.cli import run_auth_command
from mcp_gateway.auth.loopback import is_loopback_redirect, valid_loopback_path
from mcp_gateway.auth.logging import AUTHORIZE_DENIED
from mcp_gateway.auth.pages import safe_form_action_origin
from mcp_gateway.auth.security import digest, new_token
from mcp_gateway.auth.store import AuthStore

pytestmark = pytest.mark.anyio

PATH = "/callback"
ACCEPTED = [
    "http://127.0.0.1:49152/callback",
    "http://127.0.0.1/callback",
    "http://localhost:8765/callback",
    "http://localhost:1/callback",
    "http://[::1]:65535/callback",
    "http://[::1]/callback",
]
REFUSED = [
    "https://127.0.0.1:49152/callback",
    "https://localhost/callback",
    "https://agent.example.invalid/callback",
    "http://agent.example.invalid/callback",
    "http://localhost.evil.example/callback",
    "http://127.0.0.1.example/callback",
    "http://127.1/callback",
    "http://0x7f.0.0.1/callback",
    "http://2130706433/callback",
    "http://[0:0::1]/callback",
    "http://LOCALHOST/callback",
    "HTTP://localhost/callback",
    "http://localhost./callback",
    "http://a@127.0.0.1/callback",
    "http://a:b@localhost:8765/callback",
    "http://127.0.0.1:0/callback",
    "http://127.0.0.1:080/callback",
    "http://127.0.0.1:65536/callback",
    "http://localhost:80/callback",
    "http://127.0.0.1:/callback",
    "http://127.0.0.1:8765/other",
    "http://127.0.0.1:8765/callback/",
    "http://127.0.0.1:8765/Callback",
    "http://127.0.0.1:8765/%63allback",
    "http://127.0.0.1:8765/x/../callback",
    "http://127.0.0.1:8765",
    "http://127.0.0.1:8765/callback?x=1",
    "http://127.0.0.1:8765/callback?",
    "http://127.0.0.1:8765/callback#frag",
    "http://127.0.0.1:8765/callback\n",
    "//127.0.0.1:8765/callback",
]


# --- the rule ---------------------------------------------------------------------------

@pytest.mark.parametrize("uri", ACCEPTED)
def test_loopback_rule_accepts_the_three_hosts_and_any_port(uri):
    assert is_loopback_redirect(uri, PATH)


@pytest.mark.parametrize("uri", REFUSED)
def test_loopback_rule_refuses_other_spellings(uri):
    assert not is_loopback_redirect(uri, PATH)


@pytest.mark.parametrize("uri", ACCEPTED)
def test_accepted_uris_are_already_in_parsed_form(uri):
    """The SDK compares parsed URLs at /token; for accepted URIs that equals comparing the raw values."""
    assert str(AnyUrl(uri)) == uri


def test_loopback_rule_is_off_without_a_path():
    assert not is_loopback_redirect(ACCEPTED[0], None)
    assert not is_loopback_redirect(ACCEPTED[0], "")


@pytest.mark.parametrize("path,ok", [
    ("/callback", True), ("/oauth/callback", True), ("/cb-1_x~y.z", True),
    ("callback", False), ("/", False), ("//callback", False), ("/callback/", False), ("/./callback", False),
    ("/../callback", False), ("/.hidden", False), ("/call back", False), ("/%63allback", False),
    ("/callback?x", False), ("/callback#x", False), ("/café", False), ("", False),
])
def test_registered_loopback_path_is_plain(path, ok):
    assert valid_loopback_path(path) is ok


def test_consent_page_may_post_to_every_loopback_host():
    assert safe_form_action_origin("http://127.0.0.1:8765/callback") == "http://127.0.0.1:8765"
    assert safe_form_action_origin("http://[::1]:8765/callback") == "http://[::1]:8765"
    assert safe_form_action_origin("http://localhost/callback") == "http://localhost"
    assert safe_form_action_origin("http://127.0.0.2/callback") is None
    assert safe_form_action_origin("http://agent.example.invalid/callback") is None


# --- the gateway ---------------------------------------------------------------------------

def loopback_client(gw) -> tuple[str, str]:
    client_id, secret = register_client(gw, scopes=("training:read",))
    assert gw.store.set_client_loopback(client_id, PATH)
    return client_id, secret


async def start(gw, client_id: str, challenge: str, redirect_uri: str):
    return await gw.http.get("/authorize", params={
        "response_type": "code", "client_id": client_id, "redirect_uri": redirect_uri,
        "code_challenge": challenge, "code_challenge_method": "S256", "resource": RESOURCE,
        "scope": "training:read", "state": "client-state",
    })


async def code_for(gw, client_id: str, challenge: str, redirect_uri: str) -> str:
    response = await start(gw, client_id, challenge, redirect_uri)
    assert response.status_code in (302, 303), response.text
    state = parse_qs(urlparse(response.headers["location"]).query)["state"][0]
    callback = await gw.http.get("/oauth/github/callback", params={"state": state, "code": "gh-code-1"})
    assert callback.status_code == 200, callback.text
    origin = safe_form_action_origin(redirect_uri)
    assert origin and f"form-action 'self' {origin};" in callback.headers["content-security-policy"]
    pending = gw.store.get_pending_by_state(state)
    granted = await form_post(gw.http, f"/oauth/consent?request={pending.id}",
                              [("csrf", pending.consent_csrf), ("scope", "training:read")])
    assert granted.status_code in (302, 303), granted.text
    location = granted.headers["location"]
    assert location.startswith(redirect_uri + "?")
    return parse_qs(urlparse(location).query)["code"][0]


async def exchange(gw, client_id: str, secret: str, code: str, verifier: str, redirect_uri: str):
    return await form_post(gw.http, "/token", {
        "grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri,
        "client_id": client_id, "client_secret": secret, "code_verifier": verifier,
    })


@pytest.mark.parametrize("redirect_uri", ACCEPTED)
async def test_loopback_login_works_on_the_client_that_enabled_it(gw, redirect_uri):
    client_id, secret = loopback_client(gw)
    verifier, challenge = pkce()
    code = await code_for(gw, client_id, challenge, redirect_uri)
    response = await exchange(gw, client_id, secret, code, verifier, redirect_uri)
    assert response.status_code == 200, response.text
    assert response.json()["scope"] == "training:read"


async def test_registered_uri_still_works_on_a_loopback_client(gw):
    client_id, secret = loopback_client(gw)
    verifier, challenge = pkce()
    code = await code_for(gw, client_id, challenge, REDIRECT)
    assert (await exchange(gw, client_id, secret, code, verifier, REDIRECT)).status_code == 200


@pytest.mark.parametrize("redirect_uri", ACCEPTED[::2])
async def test_loopback_is_refused_without_the_flag(gw, redirect_uri, auth_logs):
    client_id, _ = register_client(gw)  # the claude client: registered URI only
    _, challenge = pkce()
    response = await start(gw, client_id, challenge, redirect_uri)
    assert response.status_code == 400 and "location" not in response.headers
    assert f"{AUTHORIZE_DENIED} invalid_request" in auth_logs.getvalue()


async def test_disabling_the_flag_refuses_loopback_again(gw):
    client_id, _ = loopback_client(gw)
    assert gw.store.set_client_loopback(client_id, None)
    _, challenge = pkce()
    assert (await start(gw, client_id, challenge, ACCEPTED[0])).status_code == 400


@pytest.mark.parametrize("redirect_uri", [uri for uri in REFUSED if "\n" not in uri])
async def test_other_redirect_uris_are_refused_on_a_loopback_client(gw, redirect_uri):
    client_id, _ = loopback_client(gw)
    _, challenge = pkce()
    response = await start(gw, client_id, challenge, redirect_uri)
    assert response.status_code == 400, redirect_uri
    assert "location" not in response.headers
    assert gw.github.redirect_uris == []  # never reached the login


async def test_post_authorize_checks_the_raw_value_too(gw):
    client_id, _ = loopback_client(gw)
    _, challenge = pkce()
    params = {"response_type": "code", "client_id": client_id, "code_challenge": challenge,
              "code_challenge_method": "S256", "resource": RESOURCE, "scope": "training:read"}
    refused = await form_post(gw.http, "/authorize", {**params, "redirect_uri": "http://127.1/callback"})
    assert refused.status_code == 400
    accepted = await form_post(gw.http, "/authorize", {**params, "redirect_uri": ACCEPTED[0]})
    assert accepted.status_code in (302, 303), accepted.text


async def test_head_authorize_with_a_form_is_checked_too(gw):
    """Starlette routes HEAD to the authorize handler, which then reads the form."""
    client_id, _ = loopback_client(gw)
    _, challenge = pkce()
    body = urlencode({"response_type": "code", "client_id": client_id, "code_challenge": challenge,
                      "code_challenge_method": "S256", "resource": RESOURCE, "scope": "training:read",
                      "redirect_uri": "http://127.1/callback"})
    response = await gw.http.request("HEAD", "/authorize", content=body.encode("ascii"),
                                     headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert response.status_code == 400
    assert gw.github.redirect_uris == []


async def test_two_redirect_uris_or_client_ids_are_refused(gw):
    client_id, _ = loopback_client(gw)
    _, challenge = pkce()
    base = [("response_type", "code"), ("code_challenge", challenge), ("code_challenge_method", "S256"),
            ("resource", RESOURCE), ("scope", "training:read")]
    two_uris = base + [("client_id", client_id), ("redirect_uri", ACCEPTED[0]),
                       ("redirect_uri", "https://agent.example.invalid/callback")]
    assert (await gw.http.get("/authorize", params=two_uris)).status_code == 400
    other_id, _ = register_client(gw)
    two_ids = base + [("client_id", other_id), ("client_id", client_id), ("redirect_uri", ACCEPTED[0])]
    assert (await gw.http.get("/authorize", params=two_ids)).status_code == 400


@pytest.mark.parametrize("token_uri", [
    "http://127.0.0.1:49153/callback",   # another port
    "http://localhost:49152/callback",   # another loopback host
    "http://127.1:49152/callback",       # another spelling of the same address
    "http://127.0.0.1:49152/other",
])
async def test_token_step_needs_the_authorize_redirect_uri(gw, token_uri):
    client_id, secret = loopback_client(gw)
    verifier, challenge = pkce()
    code = await code_for(gw, client_id, challenge, "http://127.0.0.1:49152/callback")
    response = await exchange(gw, client_id, secret, code, verifier, token_uri)
    assert response.status_code == 400
    assert "access_token" not in response.text


# --- the command line and the stored format ------------------------------------------------

def test_set_redirects_enables_loopback_without_touching_the_secret(tmp_path, capsys, backend):
    pepper = secrets.token_urlsafe(32)
    env = {"GATEWAY_TOKEN_PEPPER": pepper}
    config = tmp_path / "gateway.toml"
    config.write_text(config_text(backend[1]) + PROFILE, "utf-8")
    auth_db = tmp_path / "auth.db"
    assert run_auth_command(["create-client", "--config", str(config), "--auth-db", str(auth_db),
                             "--client", "claude", "--max-scopes", "training:read"], env) == 0
    out = capsys.readouterr().out
    client_id = next(line for line in out.splitlines() if line.startswith("client_id:")).split(":", 1)[1].strip()
    secret = next(line for line in out.splitlines() if line.startswith("client_secret:")).split(":", 1)[1].strip()
    before = AuthStore(auth_db).get_client(client_id)
    assert before.allow_loopback is False and before.loopback_path is None

    base = ["set-redirects", "--auth-db", str(auth_db), "--client-id", client_id]
    assert run_auth_command([*base, "--allow-loopback", "--loopback-path", PATH], env) == 0
    captured = capsys.readouterr()
    assert captured.out.strip() == "ok"
    assert secret not in captured.out + captured.err and before.secret_digest not in captured.out + captured.err
    after = AuthStore(auth_db).get_client(client_id)
    assert after.allow_loopback is True and after.loopback_path == PATH
    assert after.secret_digest == before.secret_digest == digest(pepper, secret)
    assert after.redirect_uris == before.redirect_uris == [REDIRECT]
    assert after.max_scopes == before.max_scopes

    # Refusals change nothing.
    for bad in (["--allow-loopback"], ["--allow-loopback", "--loopback-path", "callback"],
                ["--allow-loopback", "--loopback-path", "/callback?x=1"],
                ["--no-loopback", "--loopback-path", PATH]):
        assert run_auth_command([*base, *bad], env) == 1
    assert AuthStore(auth_db).get_client(client_id) == after
    assert run_auth_command(["set-redirects", "--auth-db", str(auth_db), "--client-id", "nope",
                             "--allow-loopback", "--loopback-path", PATH], env) == 1
    with pytest.raises(SystemExit):  # one of the two is required, and not both
        run_auth_command([*base, "--no-loopback", "--allow-loopback", "--loopback-path", PATH], env)
    with pytest.raises(SystemExit):
        run_auth_command(base, env)

    capsys.readouterr()
    assert run_auth_command([*base, "--no-loopback"], env) == 0
    assert capsys.readouterr().out.strip() == "ok"
    off = AuthStore(auth_db).get_client(client_id)
    assert off.allow_loopback is False and off.loopback_path is None
    assert off.secret_digest == before.secret_digest


def test_create_client_can_enable_loopback(tmp_path, capsys, backend):
    env = {"GATEWAY_TOKEN_PEPPER": secrets.token_urlsafe(32)}
    config = tmp_path / "gateway.toml"
    config.write_text(config_text(backend[1]) + PROFILE, "utf-8")
    base = ["create-client", "--config", str(config), "--auth-db", str(tmp_path / "auth.db"), "--client", "claude"]
    assert run_auth_command([*base, "--allow-loopback"], env) == 1  # no path
    assert run_auth_command([*base, "--loopback-path", PATH], env) == 1  # path without the flag
    assert run_auth_command([*base, "--allow-loopback", "--loopback-path", PATH], env) == 0
    out = capsys.readouterr().out
    client_id = next(line for line in out.splitlines() if line.startswith("client_id:")).split(":", 1)[1].strip()
    row = AuthStore(tmp_path / "auth.db").get_client(client_id)
    assert row.allow_loopback is True and row.loopback_path == PATH and row.redirect_uris == [REDIRECT]


def test_client_rows_from_before_loopback_load_with_the_flag_off(tmp_path):
    path = tmp_path / "auth.db"
    AuthStore(path)
    client_id = new_token()
    with closing(sqlite3.connect(path)) as conn:  # the clients table as earlier versions created it
        conn.executescript(
            "DROP TABLE clients;"
            "CREATE TABLE clients (client_id TEXT PRIMARY KEY, secret_digest TEXT NOT NULL, profile TEXT NOT NULL,"
            " redirect_uris TEXT NOT NULL, max_scopes TEXT NOT NULL, created_at INTEGER NOT NULL,"
            " last_used_at INTEGER NOT NULL);")
        conn.execute("INSERT INTO clients VALUES (?, 'digest', 'claude', ?, '[\"training:read\"]', 1, 1)",
                     (client_id, f'["{REDIRECT}"]'))
        conn.commit()
    store = AuthStore(path)
    row = store.get_client(client_id)
    assert row.allow_loopback is False and row.loopback_path is None
    assert row.redirect_uris == [REDIRECT] and row.secret_digest == "digest"
    assert store.set_client_loopback(client_id, PATH)
    assert store.get_client(client_id).loopback_path == PATH
    AuthStore(path)  # a second start does not add the columns again
