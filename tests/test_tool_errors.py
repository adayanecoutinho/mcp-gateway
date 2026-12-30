"""Backend failures as the MCP client sees them, in both protocol eras.

`tools/call` answers a backend timeout or error with a `CallToolResult`
whose `isError` is set; `resources/read` and `prompts/get` keep the JSON-RPC
internal error. A tool that is not declared read-only may have done its work
before the failure, so its answer says the outcome is unknown. The gateway server runs in process, and the failing
backends are real `BackendClient`s pointed at fictional loopback listeners.
"""

from __future__ import annotations

import dataclasses
import json
import re
import socket
import threading
import tomllib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import mcp_types as types
import pytest
from mcp import Client
from mcp.shared.exceptions import MCPError

from conftest import NOTICE, config_text, free_port, new_key, start_backend
from mcp_gateway import audit
from mcp_gateway.backend import MODERN_PROTOCOL, BackendClient, BackendSnapshot, call_mode
from mcp_gateway.catalog import build_catalog
from mcp_gateway.config import load_backend_keys, parse_config
from mcp_gateway.policy import ClientView
from mcp_gateway.server import build_server

pytestmark = pytest.mark.anyio

MODES = ["auto", "legacy"]
TOOL = "training_exercise_progression"  # no annotations at all
READ_TOOL = "training_session_summary"
WRITE_TOOL = "training_cycle_state"
HINTLESS_TOOL = "training_constraints"  # annotations without read_only_hint
MAY_WRITE = [TOOL, WRITE_TOOL, HINTLESS_TOOL]
ANNOTATIONS = {
    "session_summary": types.ToolAnnotations(read_only_hint=True),
    "cycle_state": types.ToolAnnotations(read_only_hint=False),
    "training_constraints": types.ToolAnnotations(open_world_hint=False),
}
# Written out, not imported: the owner approved these exact words.
UNKNOWN_OUTCOME = "Não sei se a ação foi concluída. Confira antes de repetir."
PROMPT = "training_weekly_review"
RESOURCE = "notes://methodology/a.md"
REQUEST_ID = re.compile(r"\(request [0-9a-f]{32}\)$")
DETAIL = f"Backend: training\n\n{NOTICE}"  # what follows the message of every failed call (ADR 011)
# Words that would only appear if a backend detail leaked into the answer.
LEAK_MARKERS = ("ZEBRAMARKER", "Traceback", "127.0.0.1", "http://", "Connect", "Error:")


def snapshot() -> BackendSnapshot:
    return BackendSnapshot(
        tools=[types.Tool(name=name, input_schema={"type": "object"}, annotations=ANNOTATIONS.get(name))
               for name in ("session_summary", "exercise_progression", "training_constraints",
                            "cycle_state", "weekly_cardio")],
        resources=[types.Resource(name="rules", uri=RESOURCE)],
        prompts=[types.Prompt(name="weekly_review")],
    )


def gateway(backend_port: int, *, timeout: float = 20.0, client: object | None = None):
    config = parse_config(tomllib.loads(config_text(backend_port)))
    backend_config = dataclasses.replace(config.backends["training"], timeout_seconds=timeout)
    config = dataclasses.replace(config, backends={"training": backend_config})
    view = ClientView(client=config.clients["local-dev"], config=config,
                      catalog=build_catalog(config, {"training": snapshot()}))
    backend = client or BackendClient(backend_config, b"\0" * 32)
    return build_server(lambda ctx: view, {"training": backend}, "Fictional gateway.")


@pytest.fixture
def silent_port():
    """A loopback listener that accepts connections and never answers."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    held: list[socket.socket] = []
    stop = threading.Event()

    def accept() -> None:
        listener.settimeout(0.2)
        while not stop.is_set():
            try:
                held.append(listener.accept()[0])
            except OSError:
                continue

    thread = threading.Thread(target=accept, daemon=True)
    thread.start()
    try:
        yield listener.getsockname()[1]
    finally:
        stop.set()
        thread.join(timeout=5)
        for conn in held:
            conn.close()
        listener.close()


def assert_tool_error(result: types.CallToolResult, message: str) -> None:
    assert result.is_error is True
    block, detail = result.content
    assert REQUEST_ID.sub("(request)", block.text) == f"{message} (request)"
    assert detail.text == DETAIL
    for marker in LEAK_MARKERS:
        assert marker not in block.text + detail.text


@pytest.fixture
def audited(monkeypatch):
    """The audit events of the test, as the gateway records them."""
    events: list[dict] = []
    monkeypatch.setattr(audit, "record", lambda **event: events.append(event))
    return events


def assert_audited(events: list[dict], result: types.CallToolResult, tool: str, outcome: str) -> None:
    """One line per call, with the same outcome as always and the request id of the answer."""
    [event] = [event for event in events if event["event"] == "mcp.call"]
    assert (event["tool"], event["outcome"]) == (tool, outcome)
    assert result.content[0].text.endswith(f"(request {event['request_id']})")


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("tool", MAY_WRITE)
async def test_backend_timeout_is_a_tool_error(silent_port, audited, tool, mode):
    server = gateway(silent_port, timeout=0.5)
    async with Client(server, mode=mode) as client:
        result = await client.call_tool(tool, {"exercise": "ZEBRAMARKER"})
    assert_audited(audited, result, tool, "timeout")
    assert_tool_error(result, UNKNOWN_OUTCOME)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("tool", MAY_WRITE)
async def test_unreachable_backend_is_a_tool_error(audited, tool, mode):
    """Nothing was sent here, but the gateway cannot tell: the warning is the same."""
    server = gateway(free_port(), timeout=5)  # nothing listens on that port
    async with Client(server, mode=mode) as client:
        result = await client.call_tool(tool, {"exercise": "ZEBRAMARKER"})
    assert_audited(audited, result, tool, "backend_error")
    assert_tool_error(result, UNKNOWN_OUTCOME)


@pytest.mark.parametrize("mode", MODES)
async def test_a_read_only_tool_keeps_the_plain_messages(silent_port, audited, mode):
    for port, timeout, message, outcome in ((silent_port, 0.5, "Backend timeout", "timeout"),
                                            (free_port(), 5, "Backend error", "backend_error")):
        audited.clear()
        async with Client(gateway(port, timeout=timeout), mode=mode) as client:
            result = await client.call_tool(READ_TOOL, {})
        assert_audited(audited, result, READ_TOOL, outcome)
        assert_tool_error(result, message)


class RecordingBackend:
    """A real HTTP backend that does the write of each `tools/call` and then never answers it."""

    def __init__(self, answer: str):
        self.requests: list[tuple[str, str | None]] = []
        released = self.released = threading.Event()
        requests = self.requests

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self) -> None:
                rpc = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append((rpc["method"], (rpc.get("params") or {}).get("name")))
                if answer == "silent":
                    released.wait(30)
                self.close_connection = True

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def stop(self) -> None:
        self.released.set()
        self.server.shutdown()
        self.server.server_close()


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("tool, original", [(WRITE_TOOL, "cycle_state"), (TOOL, "exercise_progression")])
@pytest.mark.parametrize("answer, outcome", [("silent", "timeout"), ("dropped", "backend_error")])
async def test_a_write_done_without_an_answer_is_sent_once(audited, answer, outcome, tool, original, mode):
    backend = RecordingBackend(answer)
    try:
        async with Client(gateway(backend.port, timeout=2), mode=mode) as client:
            result = await client.call_tool(tool, {})
    finally:
        backend.stop()
    assert backend.requests == [("tools/call", original)]
    assert_audited(audited, result, tool, outcome)
    assert_tool_error(result, UNKNOWN_OUTCOME)


@pytest.mark.parametrize("mode", MODES)
async def test_a_tool_that_is_not_allowed_stays_unknown(mode):
    async with Client(gateway(free_port(), timeout=5), mode=mode) as client:
        for name in ("training_weekly_cardio", "no_such_tool"):  # off the allowlist, and missing
            with pytest.raises(MCPError) as caught:
                await client.call_tool(name, {})
            assert caught.value.error.code == types.INVALID_PARAMS
            assert caught.value.error.message == f"Unknown tool: {name}"


@pytest.mark.parametrize("mode", MODES)
async def test_resources_and_prompts_keep_the_internal_error(mode):
    server = gateway(free_port(), timeout=5)
    async with Client(server, mode=mode) as client:
        for call in (lambda: client.read_resource(RESOURCE), lambda: client.get_prompt(PROMPT, {"focus": "x"})):
            with pytest.raises(MCPError) as caught:
                await call()
            assert caught.value.error.code == types.INTERNAL_ERROR
            message, _, detail = caught.value.error.message.partition("\n\n")
            assert REQUEST_ID.sub("(request)", message) == "Backend error (request)"
            assert detail == DETAIL


@pytest.mark.parametrize("mode", MODES)
async def test_resources_and_prompts_keep_the_timeout_message(silent_port, mode):
    server = gateway(silent_port, timeout=0.5)
    async with Client(server, mode=mode) as client:
        for call in (lambda: client.read_resource(RESOURCE), lambda: client.get_prompt(PROMPT, {"focus": "x"})):
            with pytest.raises(MCPError) as caught:
                await call()
            message, _, detail = caught.value.error.message.partition("\n\n")
            assert REQUEST_ID.sub("(request)", message) == "Backend timeout (request)"
            assert detail == DETAIL


class RawFailingBackend:
    """A backend client whose failure carries detail the answer must drop."""

    async def call_tool(self, *args, **kwargs):
        raise RuntimeError("ZEBRAMARKER at http://127.0.0.1:9/mcp\nTraceback (most recent call last)")


@pytest.mark.parametrize("mode", MODES)
async def test_failure_detail_never_reaches_the_client(mode):
    server = gateway(free_port(), client=RawFailingBackend())
    async with Client(server, mode=mode) as client:
        result = await client.call_tool(TOOL, {})
    assert_tool_error(result, UNKNOWN_OUTCOME)


class ToolErrorBackend:
    """A backend client whose tool itself answers with isError set."""

    async def call_tool(self, *args, **kwargs):
        return types.CallToolResult(content=[types.TextContent(type="text", text="Exercise not found: QUOKKA")],
                                    structured_content={"code": "not_found"}, is_error=True)


@pytest.mark.parametrize("mode", MODES)
async def test_backend_is_error_is_passed_through(mode):
    server = gateway(free_port(), client=ToolErrorBackend())
    async with Client(server, mode=mode) as client:
        result = await client.call_tool(TOOL, {})
    assert result.is_error is True
    assert [block.text for block in result.content] == ["Exercise not found: QUOKKA"]
    assert result.structured_content == {"code": "not_found"}


@pytest.mark.parametrize("mode", MODES)
async def test_backend_is_error_is_passed_through_end_to_end(tmp_path, mode):
    """The fictional backend's own tool error crosses the real gateway client unchanged."""
    key = new_key()
    backend, port = start_backend(tmp_path, key)
    try:
        config = parse_config(tomllib.loads(config_text(port)))
        [raw] = load_backend_keys(config, {"GATEWAY_KEY_TRAINING": key}).values()
        client = BackendClient(config.backends["training"], raw)
        server = gateway(port, client=client)
        async with Client(server, mode=mode) as mcp_client:
            result = await mcp_client.call_tool(TOOL, {})  # "exercise" is required: a tool error
        assert result.is_error is True
        assert not REQUEST_ID.search(result.content[0].text)
    finally:
        backend.stop()

def test_call_mode_follows_the_negotiated_version():
    assert call_mode(None) == MODERN_PROTOCOL
    assert call_mode("2026-07-28") == "2026-07-28"
    assert call_mode("2025-11-25") == "legacy"
    assert call_mode("2025-06-18") == "legacy"


async def test_discovery_records_the_negotiated_version(tmp_path):
    key = new_key()
    backend, port = start_backend(tmp_path, key)
    try:
        config = parse_config(tomllib.loads(config_text(port)))
        [raw] = load_backend_keys(config, {"GATEWAY_KEY_TRAINING": key}).values()
        client = BackendClient(config.backends["training"], raw)
        assert client.negotiated_version is None
        await client.discover("0" * 32)
        assert client.negotiated_version == "2026-07-28"
        result = await client.call_tool("cycle_state", {}, subject="local-dev", scopes=["training:read"],
                                        request_id="1" * 32)
        assert result.is_error is False
    finally:
        backend.stop()


async def test_calls_use_the_handshake_when_discovery_negotiated_it(tmp_path):
    """A backend that negotiated a handshake-era version is called through initialize."""
    key = new_key()
    backend, port = start_backend(tmp_path, key)
    try:
        config = parse_config(tomllib.loads(config_text(port)))
        [raw] = load_backend_keys(config, {"GATEWAY_KEY_TRAINING": key}).values()
        client = BackendClient(config.backends["training"], raw)
        client.negotiated_version = "2025-11-25"
        assert call_mode(client.negotiated_version) == "legacy"
        result = await client.call_tool("cycle_state", {}, subject="local-dev", scopes=["training:read"],
                                        request_id="2" * 32)
        assert result.is_error is False
        assert "refused" not in backend.output()
    finally:
        backend.stop()
