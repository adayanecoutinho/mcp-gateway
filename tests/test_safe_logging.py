"""The process log handler: a failure inside it stays inside it, and calls are not mixed up."""

from __future__ import annotations

import dataclasses
import io
import logging
import re
import subprocess
import sys
import threading
import tomllib

import anyio
import pytest
from mcp import Client

from conftest import (
    DEV_ARGS, QUICK_CHECKS, assert_only_the_notice, base_env, config_text, free_port, new_key, run_gateway,
    start_backend,
)
from faulty_backend import Fault, FaultyBackend
from mcp_gateway import backend, safe_logging
from mcp_gateway.backend import BackendClient, BackendFailure, BackendRedirect, BackendTimeout
from mcp_gateway.config import parse_config
from test_tool_errors import (  # noqa: F401 - `audited` is a fixture
    READ_TOOL, UNKNOWN_OUTCOME, WRITE_TOOL, assert_audited, assert_tool_error, audited, gateway,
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


def test_the_line_about_a_lost_line_shows_nothing_of_the_error(capsys):
    def broken(*args, **kwargs):
        raise RuntimeError("ZEBRAMARKER")

    safe_logging.attempt(broken, "ZEBRAMARKER", backend="ZEBRAMARKER")
    assert capsys.readouterr() == ("", "mcp-gateway: a log line could not be written\n")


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


CYCLE = """
import os, threading
from mcp_gateway import safe_logging
first, second = ValueError("ZEBRAMARKER"), KeyError("ZEBRAMARKER")
first.__cause__, second.__cause__ = second, first
safe_logging.configure()
limit = threading.Timer(3, os._exit, [9])  # an endless loop also fills the memory, so it ends soon
limit.start()
safe_logging.unexpected_error(first)
limit.cancel()
"""


def test_errors_that_cause_each_other_are_shown_once():
    done = subprocess.run([sys.executable, "-c", CYCLE], capture_output=True, text=True, timeout=60, env=base_env())
    assert done.returncode == 0, "the log line did not end in 3 seconds"
    assert done.stderr.splitlines()[1:] == ["  error ValueError", "  caused by KeyError"]


def test_a_long_stack_keeps_the_place_of_the_error(stderr):
    def innermost():
        raise ValueError("ZEBRAMARKER")

    def descend(depth: int):
        return descend(depth - 1) if depth else innermost()

    try:
        descend(60)
    except ValueError as exc:
        safe_logging.unexpected_error(exc)
    lines = stderr.getvalue().splitlines()
    assert lines[2] == "    ... 33 earlier calls"  # this test, 61 of descend and the last one, less 30
    assert len(lines) == 33 and ".innermost:" in lines[-1]


def gateway_code(source: str) -> dict:
    """Run `source` as if it were a module of the gateway, so its errors come from the gateway's code."""
    module = {"__name__": "mcp_gateway.fictional"}
    exec(source, module)  # noqa: S102 - fixed text from this file
    return module


BROKEN = """
def deep():
    error = ValueError("ZEBRAMARKER")
    for _ in range(3000):
        error = ExceptionGroup("ZEBRAMARKER", [error])
    return error
ERRORS = {
    "timeout": lambda: TimeoutError("ZEBRAMARKER"),
    "group never raised inside": lambda: ExceptionGroup("ZEBRAMARKER", [ValueError("ZEBRAMARKER")]),
    "very deep group": deep,
}
def broken(kind):
    raise ERRORS[kind]()
"""


@pytest.mark.parametrize("kind, answer, outcome", [
    ("timeout", "Backend timeout", "timeout"),
    ("group never raised inside", "Backend error", "backend_error"),
    ("very deep group", "Backend error", "backend_error"),
])
async def test_an_error_the_gateway_raises_is_logged_as_its_own(audited, stderr, monkeypatch,  # noqa: F811
                                                                kind, answer, outcome):
    """The log names the gateway; the client's answer and the audit line are the ones of always."""
    broken = gateway_code(BROKEN)["broken"]
    monkeypatch.setattr(backend, "call_mode", lambda negotiated: broken(kind))
    async with Client(gateway(1), mode="auto") as client:
        result = await client.call_tool(READ_TOOL, {})
    assert_tool_error(result, answer)
    assert_audited(audited, result, READ_TOOL, outcome)
    text = stderr.getvalue()
    assert "ERROR mcp_gateway unexpected gateway error backend=training request=" in text, text
    assert re.search(r"^    at mcp_gateway\.fictional\.broken:\d+$", text, re.M), text
    assert "backend call failed" not in text and "ZEBRAMARKER" not in text


async def test_a_backend_that_is_slow_is_still_the_backends_timeout(stderr):
    """Protection: the time limit is raised in the gateway's process, but not by its code."""
    faulty = FaultyBackend(1)
    faulty.faults["tools/call"] = Fault(together=threading.Barrier(2))  # nobody else comes
    config = parse_config(tomllib.loads(config_text(faulty.port))).backends["training"]
    client = BackendClient(dataclasses.replace(config, timeout_seconds=0.5), b"\0" * 32)
    try:
        with pytest.raises(BackendTimeout):
            await client.call_tool("cycle_state", {}, subject="a", scopes=[], request_id="r")
    finally:
        faulty.faults["tools/call"].together.abort()
        faulty.stop()
    assert stderr.getvalue().endswith("backend call failed backend=training request=r "
                                      "error=mcp_gateway.backend.BackendTimeout\n")


async def test_a_gateway_error_after_a_redirect_is_logged_too(stderr):
    op = gateway_code("""
async def op(client):
    try:
        await client.call_tool("cycle_state", {})
    except Exception:
        pass
    raise KeyError("ZEBRAMARKER")
""")["op"]
    faulty = FaultyBackend(1)
    faulty.faults["tools/call"] = Fault(status=307, headers={"Location": "/moved"})
    client = BackendClient(parse_config(tomllib.loads(config_text(faulty.port))).backends["training"], b"\0" * 32)
    try:
        with pytest.raises(BackendRedirect):  # the caller sees what it saw before
            await client._with_client(op, subject="a", scopes=[], request_id="r")
    finally:
        faulty.stop()
    text = stderr.getvalue()
    assert "ERROR mcp_gateway unexpected gateway error backend=training request=r error=KeyError\n" in text, text
    assert re.search(r"^    at mcp_gateway\.fictional\.op:\d+$", text, re.M), text
    assert "backend call failed backend=training request=r status=307 error=mcp_gateway.backend.BackendRedirect" in text
    assert "ZEBRAMARKER" not in text and "/moved" not in text


GATEWAY_ERROR = """
from mcp_gateway import backend
real = backend.BackendClient._with_client
async def failing(self, op, **kwargs):
    async def broken_op(client):
        await op(client)
        return backend.assertion.sign(None, audience="a", subject="b", scopes=[], method="c", name=None)
    return await real(self, broken_op, **kwargs)
backend.BackendClient._with_client = failing
"""


@pytest.mark.parametrize("fault, state, reason", [
    (None, "not answering yet", r"the error is in the gateway: \S+ at mcp_gateway\.assertion\.sign:\d+"),
    (Fault(307, headers={"Location": "/moved"}), "isolated",
     "its configured URL answers with a redirect. Configure the URL that answers directly"),
])
async def test_a_gateway_error_at_start_says_so(tmp_path, fault, state, reason):
    key = new_key()
    real, real_port = start_backend(tmp_path, key)
    faulty = FaultyBackend(real_port)
    if fault:
        faulty.faults["tools/list"] = fault
    proc, port = run_gateway(tmp_path, config_text(faulty.port), key, *DEV_ARGS, times=QUICK_CHECKS,
                             patch=GATEWAY_ERROR)
    try:
        shown = await assert_only_the_notice(proc, port, faulty, state, reason)
    finally:
        proc.stop()
        faulty.stop()
        real.stop()
    assert "/moved" not in shown and key not in shown
