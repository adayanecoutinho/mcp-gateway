"""End to end on loopback: client -> gateway -> fictional backend, all real processes."""

from __future__ import annotations

import json
import re
import secrets
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import MCPError

from conftest import (
    DEV_ARGS, QUICK_CHECKS, assert_only_the_notice, config_text, new_key, run_gateway, start_backend, wait_for_health,
)
from faulty_backend import FaultyBackend

pytestmark = pytest.mark.anyio

# Marker words carried in arguments and echoed back in results. None may
# appear in any log of the gateway or the backend (ADR 003).
MARKERS = ("ZEBRAMARKER", "QUOKKAMARKER")
ALLOWED = {"training_session_summary", "training_exercise_progression", "training_constraints",
           "training_cycle_state"}
# "auto" negotiates 2026-07-28 through server/discover; "legacy" uses the initialize handshake.
MODES = ["auto", "legacy"]


def audit_lines(proc) -> list[dict]:
    return [json.loads(line) for line in proc.stdout().splitlines() if line.startswith("{")]


@pytest.mark.parametrize("mode", MODES)
async def test_client_sees_only_allowed_tools_and_calls_reach_backend(stack, mode):
    async with Client(stack["url"], mode=mode) as client:
        tools = {tool.name for tool in (await client.list_tools()).tools}
        assert tools == ALLOWED

        result = await client.call_tool("training_exercise_progression", {"exercise": MARKERS[0]})
        assert MARKERS[0] in result.content[0].text  # the backend accepted the assertion and answered

        prompt = await client.get_prompt("training_weekly_review", {"focus": MARKERS[1]})
        assert MARKERS[1] in prompt.messages[0].content.text

        resources = (await client.list_resources()).resources
        assert [str(r.uri) for r in resources] == ["notes://methodology/example-rules.md"]
        read = await client.read_resource("notes://methodology/example-rules.md")
        assert "Fictional rules" in read.contents[0].text

        # Instructions are composed and cite public names only.
        instructions = client.instructions or ""
    assert "## Backend: training" in instructions
    assert "training_cycle_state" in instructions
    assert " cycle_state" not in instructions

    assert "refused" not in stack["backend"].output()


@pytest.mark.parametrize("mode", MODES)
async def test_hidden_and_missing_tools_get_the_same_answer(stack, mode):
    async with Client(stack["url"], mode=mode) as client:
        errors = []
        for name in ("training_weekly_cardio", "training_internal_maintenance", "no_such_tool"):
            with pytest.raises(MCPError) as caught:
                await client.call_tool(name, {})
            errors.append((caught.value.error.code, caught.value.error.message.replace(name, "<name>")))
        assert len(set(errors)) == 1


async def test_audit_has_no_arguments_or_content(stack):
    async with Client(stack["url"], mode="auto") as client:
        await client.call_tool("training_exercise_progression", {"exercise": MARKERS[0]})
        await client.get_prompt("training_weekly_review", {"focus": MARKERS[1]})
        await client.read_resource("notes://methodology/example-rules.md")
        with pytest.raises(MCPError):
            await client.call_tool("training_weekly_cardio", {"note": MARKERS[1]})

    for proc in (stack["gateway"], stack["backend"]):
        text = proc.output()
        for marker in MARKERS:
            assert marker not in text
        assert "notes://" not in text  # resource URIs are never logged
        assert stack["key"] not in text
        assert "X-Gateway-Assertion" not in text and "eyJ" not in text

    lines = audit_lines(stack["gateway"])
    expected_keys = {"ts", "event", "client_id", "backend", "method", "tool", "outcome", "duration_ms",
                     "request_id"}
    assert lines and all(set(line) == expected_keys for line in lines)
    calls = [(e["method"], e["tool"], e["outcome"]) for e in lines if e["event"] == "mcp.call"]
    assert ("tools/call", "training_exercise_progression", "ok") in calls
    assert ("prompts/get", None, "ok") in calls
    assert ("resources/read", None, "ok") in calls
    assert ("tools/call", "training_weekly_cardio", "denied") in calls
    assert all(line["client_id"] == "local-dev" for line in lines)


def test_backend_refuses_requests_without_assertion(stack):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}).encode()
    request = urllib.request.Request(
        f"http://127.0.0.1:{stack['backend_port']}/mcp", data=body, method="POST",
        headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
    )
    with pytest.raises(urllib.error.HTTPError) as caught:
        urllib.request.urlopen(request, timeout=5)
    assert caught.value.code == 401
    assert json.loads(caught.value.read()) == {"error": "identity.missing"}


async def test_wrong_key_is_refused_by_backend(tmp_path):
    backend, backend_port = start_backend(tmp_path, new_key())
    between, key = FaultyBackend(backend_port), new_key()
    gateway, port = run_gateway(tmp_path, config_text(between.port), key, *DEV_ARGS, times=QUICK_CHECKS)
    try:
        # Discovery is signed with the wrong key, so the gateway starts without this backend.
        shown = await assert_only_the_notice(gateway, port, between, "isolated",
                                             "it refused the gateway's key or scopes")
        assert " status=401" in shown and key not in shown and "bad_signature" not in shown
        assert "identity.bad_signature" in backend.output()
    finally:
        gateway.stop()
        between.stop()
        backend.stop()


def test_name_collision_refuses_to_start(tmp_path):
    config = config_text(18999, public_names='weekly_cardio = "training_session_summary"')
    gateway, _ = run_gateway(tmp_path, config, new_key(), *DEV_ARGS)
    try:
        assert gateway.popen.wait(timeout=30) == 2
        assert "public tool name collision" in gateway.output()
    finally:
        gateway.stop()


def test_refuses_to_start_without_a_mode(tmp_path):
    gateway, _ = run_gateway(tmp_path, config_text(18999), new_key())
    try:
        assert gateway.popen.wait(timeout=30) == 2
        assert "choose one mode" in gateway.output()
    finally:
        gateway.stop()


def test_health(stack):
    port = stack["url"].split(":")[2].split("/")[0]
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as response:
        assert json.loads(response.read()) == {"status": "ok"}


def test_module_entry_point_has_help():
    result = subprocess.run([sys.executable, "-m", "mcp_gateway", "--help"], capture_output=True, text=True)
    assert result.returncode == 0 and "--insecure-dev-no-auth" in result.stdout


def test_refuses_to_start_without_backend_key(tmp_path):
    gateway, _ = run_gateway(tmp_path, config_text(18999), None, *DEV_ARGS)
    try:
        assert gateway.popen.wait(timeout=30) == 2
        assert "GATEWAY_KEY_TRAINING" in gateway.output()
    finally:
        gateway.stop()


async def test_private_listener_needs_its_static_bearer(tmp_path):
    key, token = new_key(), secrets.token_urlsafe(32)
    backend, backend_port = start_backend(tmp_path, key)
    gateway, port = run_gateway(tmp_path, config_text(backend_port), key, "--private-no-auth",
                                "--private-client", "local-dev", "--host", "0.0.0.0",
                                env_extra={"GATEWAY_PRIVATE_TOKEN": token})
    url = f"http://127.0.0.1:{port}/mcp"
    try:
        wait_for_health(port, gateway)  # /health stays open for the healthcheck
        async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}) as http:
            transport = streamable_http_client(url, http_client=http, terminate_on_close=False)
            async with Client(transport) as client:
                assert {tool.name for tool in (await client.list_tools()).tools} == ALLOWED
        for headers in ({}, {"Authorization": "Bearer wrong-token-of-enough-length-000000000"},
                        {"Authorization": token}, {"Host": "127.0.0.1:1"}):
            request = urllib.request.Request(url, data=b"{}", method="POST",
                                             headers={"Content-Type": "application/json", **headers})
            with pytest.raises(urllib.error.HTTPError) as refused:
                urllib.request.urlopen(request, timeout=5)
            assert refused.value.code == 401
        assert "static bearer guards /mcp" in gateway.output()
        assert token not in gateway.output()
    finally:
        gateway.stop()
        backend.stop()


def test_oauth_mode_starts_refuses_anonymous_calls_and_hides_request_logs(tmp_path):
    key = new_key()
    backend, backend_port = start_backend(tmp_path, key)
    env_extra = {"GITHUB_CLIENT_ID": "example-client-id", "GITHUB_CLIENT_SECRET": secrets.token_urlsafe(16),
                 "ALLOWED_GITHUB_USER_ID": "10000001", "GATEWAY_TOKEN_PEPPER": secrets.token_urlsafe(32)}
    gateway, port = run_gateway(tmp_path, config_text(backend_port), key, "--public-url",
                                "https://gateway.example.invalid", "--auth-db", str(tmp_path / "auth" / "auth.db"),
                                env_extra=env_extra)
    try:
        wait_for_health(port, gateway)
        request = urllib.request.Request(f"http://127.0.0.1:{port}/mcp", data=b"{}", method="POST",
                                         headers={"Content-Type": "application/json"})
        with pytest.raises(urllib.error.HTTPError) as refused:
            urllib.request.urlopen(request, timeout=5)
        assert refused.value.code == 401
        assert "resource_metadata=" in refused.value.headers["WWW-Authenticate"]
    finally:
        gateway.stop()
        backend.stop()
    logs = gateway.out_path.read_text("utf-8", "replace") + gateway.err_path.read_text("utf-8", "replace")
    assert "WARNING" not in logs  # no development warning in OAuth mode
    for leak in ("POST /mcp", "GET /health", "HTTP/1.1", env_extra["GATEWAY_TOKEN_PEPPER"],
                 env_extra["GITHUB_CLIENT_SECRET"]):
        assert leak not in logs


def test_oauth_cli_writes_startup_and_auth_events_to_stderr(tmp_path):
    """The process the CLI starts must show an auth line on stderr, not only in tests."""
    key = new_key()
    backend, backend_port = start_backend(tmp_path, key)
    pepper = secrets.token_urlsafe(32)
    env_extra = {"GITHUB_CLIENT_ID": "example-client-id", "GITHUB_CLIENT_SECRET": secrets.token_urlsafe(16),
                 "ALLOWED_GITHUB_USER_ID": "10000001", "GATEWAY_TOKEN_PEPPER": pepper}
    gateway, port = run_gateway(
        tmp_path, config_text(backend_port), key, "--public-url", "https://gateway.example.invalid",
        "--auth-db", str(tmp_path / "auth" / "auth.db"), "--forwarded-allow-ips", "192.0.2.0/24",
        env_extra=env_extra)
    client_id = "does-not-exist"
    try:
        wait_for_health(port, gateway)
        query = urllib.parse.urlencode({
            "response_type": "code", "client_id": client_id,
            "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
            "code_challenge": "a" * 43, "code_challenge_method": "S256",
            "resource": "https://gateway.example.invalid/mcp", "state": "client-state",
        })
        request = urllib.request.Request(f"http://127.0.0.1:{port}/authorize?{query}")
        with pytest.raises(urllib.error.HTTPError):
            urllib.request.urlopen(request, timeout=5)
    finally:
        gateway.stop()
        backend.stop()
    err = gateway.err_path.read_text("utf-8", "replace")
    assert re.search(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z gateway.start ok$", err, re.M)
    assert re.search(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z auth.client.unknown denied$", err, re.M)
    for hidden in (client_id, pepper, env_extra["GITHUB_CLIENT_SECRET"], "192.0.2.0/24",
                   "gateway.example.invalid", "client-state"):
        assert hidden not in err
