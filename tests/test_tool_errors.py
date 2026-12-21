"""Backend failures as the MCP client sees them, in both protocol eras.

`tools/call` answers a backend timeout or error with a `CallToolResult`
whose `isError` is set; `resources/read` and `prompts/get` keep the JSON-RPC
internal error. The gateway server runs in process, and the failing
backends are real `BackendClient`s pointed at fictional loopback listeners.
"""

from __future__ import annotations

import dataclasses
import re
import socket
import threading
import tomllib

import mcp_types as types
import pytest
from mcp import Client
from mcp.shared.exceptions import MCPError

from conftest import config_text, free_port, new_key, start_backend
from mcp_gateway.backend import MODERN_PROTOCOL, BackendClient, BackendSnapshot, call_mode
from mcp_gateway.catalog import build_catalog
from mcp_gateway.config import load_backend_keys, parse_config
from mcp_gateway.policy import ClientView
from mcp_gateway.server import build_server

pytestmark = pytest.mark.anyio

MODES = ["auto", "legacy"]
TOOL = "training_exercise_progression"
PROMPT = "training_weekly_review"
RESOURCE = "notes://methodology/a.md"
REQUEST_ID = re.compile(r"\(request [0-9a-f]{32}\)$")
# Words that would only appear if a backend detail leaked into the answer.
LEAK_MARKERS = ("ZEBRAMARKER", "Traceback", "127.0.0.1", "http://", "Connect", "Error:")


def snapshot() -> BackendSnapshot:
    return BackendSnapshot(
        tools=[types.Tool(name=name, input_schema={"type": "object"})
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


def assert_tool_error(result: types.CallToolResult, kind: str) -> None:
    assert result.is_error is True
    [block] = result.content
    assert block.text.startswith(f"Backend {kind} (request ")
    assert REQUEST_ID.search(block.text)
    for marker in LEAK_MARKERS:
        assert marker not in block.text


@pytest.mark.parametrize("mode", MODES)
async def test_backend_timeout_is_a_tool_error(silent_port, mode):
    server = gateway(silent_port, timeout=0.5)
    async with Client(server, mode=mode) as client:
        result = await client.call_tool(TOOL, {"exercise": "ZEBRAMARKER"})
    assert_tool_error(result, "timeout")


@pytest.mark.parametrize("mode", MODES)
async def test_unreachable_backend_is_a_tool_error(mode):
    server = gateway(free_port(), timeout=5)  # nothing listens on that port
    async with Client(server, mode=mode) as client:
        result = await client.call_tool(TOOL, {"exercise": "ZEBRAMARKER"})
    assert_tool_error(result, "error")


@pytest.mark.parametrize("mode", MODES)
async def test_resources_and_prompts_keep_the_internal_error(mode):
    server = gateway(free_port(), timeout=5)
    async with Client(server, mode=mode) as client:
        for call in (lambda: client.read_resource(RESOURCE), lambda: client.get_prompt(PROMPT, {"focus": "x"})):
            with pytest.raises(MCPError) as caught:
                await call()
            assert caught.value.error.code == types.INTERNAL_ERROR
            assert caught.value.error.message.startswith("Backend error (request ")
            assert REQUEST_ID.search(caught.value.error.message)


class RawFailingBackend:
    """A backend client whose failure carries detail the answer must drop."""

    async def call_tool(self, *args, **kwargs):
        raise RuntimeError("ZEBRAMARKER at http://127.0.0.1:9/mcp\nTraceback (most recent call last)")


@pytest.mark.parametrize("mode", MODES)
async def test_failure_detail_never_reaches_the_client(mode):
    server = gateway(free_port(), client=RawFailingBackend())
    async with Client(server, mode=mode) as client:
        result = await client.call_tool(TOOL, {})
    assert_tool_error(result, "error")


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
