"""The process log handler: a failure inside it stays inside it, and calls are not mixed up."""

from __future__ import annotations

import dataclasses
import io
import logging
import re
import threading
import tomllib

import anyio
import pytest
from mcp import Client

from conftest import config_text, free_port
from faulty_backend import Fault, FaultyBackend
from mcp_gateway import safe_logging
from mcp_gateway.backend import BackendClient, BackendFailure
from mcp_gateway.config import parse_config
from test_tool_errors import (  # noqa: F401 - `audited` is a fixture
    UNKNOWN_OUTCOME, WRITE_TOOL, assert_audited, assert_tool_error, audited, gateway,
)

pytestmark = pytest.mark.anyio

DEEP = 3000  # more than Python's recursion limit


@pytest.fixture
def stderr():
    """What the process handler writes, with the handler the gateway installs."""
    stream = io.StringIO()
    handler = safe_logging._StderrHandler(stream)
    handler.setFormatter(safe_logging.ContentFreeFormatter())
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        yield stream
    finally:
        root.removeHandler(handler)


def chained(link: str) -> Exception:
    error = ValueError("ZEBRAMARKER")
    for _ in range(DEEP):
        outer = RuntimeError("ZEBRAMARKER")
        setattr(outer, link, error)
        error = outer
    return error


def nested() -> Exception:
    error: Exception = ValueError("ZEBRAMARKER")
    for _ in range(DEEP):
        error = ExceptionGroup("ZEBRAMARKER", [error])
    return error


ERRORS = {"cause": lambda: chained("__cause__"), "context": lambda: chained("__context__"), "group": nested}


class Failing:
    """A backend client whose call fails with a given error."""

    def __init__(self, error: Exception):
        self.error = error

    async def call_tool(self, *args, **kwargs):
        raise self.error


@pytest.mark.parametrize("kind", ERRORS)
async def test_a_very_deep_error_keeps_the_answer_and_the_audit(audited, stderr, kind):  # noqa: F811
    result, escaped = None, None
    try:
        async with Client(gateway(1, client=Failing(ERRORS[kind]())), mode="auto") as client:
            result = await client.call_tool(WRITE_TOOL, {})
    except Exception as exc:  # noqa: BLE001 - reported below: pytest cannot print an error this deep
        escaped = f"the client got {type(exc).__name__}; audit outcomes: {[event['outcome'] for event in audited]}"
    if escaped:
        pytest.fail(escaped, pytrace=False)
    assert_tool_error(result, UNKNOWN_OUTCOME)
    assert_audited(audited, result, WRITE_TOOL, "backend_error")
    text = stderr.getvalue()
    assert "ERROR mcp_gateway unexpected gateway error backend=training request=" in text
    assert "  ... cut: only the first 10 errors are shown" in text
    assert "ZEBRAMARKER" not in text and len(text.splitlines()) < 100


def test_a_very_deep_group_is_named_and_marked_as_cut(stderr):
    safe_logging.backend_failed("training", "0" * 32, nested(), 500)
    assert stderr.getvalue().endswith(f"backend=training request={'0' * 32} status=500 error=ExceptionGroup,...cut\n")


def test_a_shallow_group_shows_the_types_inside():
    group = ExceptionGroup("a", [ValueError("b"), ExceptionGroup("c", [KeyError("d"), ValueError("e")])])
    assert safe_logging.error_types(group) == "ValueError,KeyError"


@pytest.mark.parametrize("error", [RecursionError, ValueError])
@pytest.mark.parametrize("unexpected", [False, True])
async def test_a_failure_in_the_formatter_keeps_the_answer_and_the_audit(audited, stderr, monkeypatch,  # noqa: F811
                                                                         error, unexpected):
    def broken(self, record):
        raise error("ZEBRAMARKER")

    monkeypatch.setattr(safe_logging.ContentFreeFormatter, "format", broken)
    client = Failing(KeyError("ZEBRAMARKER")) if unexpected else None
    async with Client(gateway(free_port(), timeout=5, client=client), mode="auto") as session:
        result = await session.call_tool(WRITE_TOOL, {})
    assert_tool_error(result, UNKNOWN_OUTCOME)
    assert_audited(audited, result, WRITE_TOOL, "backend_error")
    assert set(stderr.getvalue().splitlines()) == {"mcp-gateway: a log line could not be written"}


async def test_calls_at_the_same_time_keep_their_backend_and_request(stderr):
    """Every answer waits for the others, so all the calls are open when the lines are written."""
    calls = 8
    together = threading.Barrier(calls)
    config = parse_config(tomllib.loads(config_text(1))).backends["training"]
    backends = {name: FaultyBackend(1) for name in ("first", "second")}
    expected = {(name, f"{name}-{number}") for name in backends for number in range(calls // 2)}
    clients = {}
    for name, backend in backends.items():
        backend.faults["tools/call"] = Fault(body=b"{", headers={"Content-Type": "application/json"},
                                             together=together)
        url = f"http://127.0.0.1:{backend.port}/mcp"
        clients[name] = BackendClient(dataclasses.replace(config, name=name, url=url), b"\0" * 32)

    async def call(name: str, request_id: str) -> None:
        with pytest.raises(BackendFailure):
            await clients[name].call_tool("cycle_state", {}, subject="a", scopes=[], request_id=request_id)

    try:
        async with anyio.create_task_group() as group:
            for name, request_id in expected:
                group.start_soon(call, name, request_id)
    finally:
        for backend in backends.values():
            backend.stop()
    for logger in ("mcp.client.streamable_http", "mcp_gateway"):  # the SDK's own line, and the gateway's
        found = re.findall(rf"(?:ERROR|WARNING) {re.escape(logger)} .*backend=(\S+) request=(\S+)", stderr.getvalue())
        assert sorted(found) == sorted(expected)
