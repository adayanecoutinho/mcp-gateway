"""Nothing a backend sends reaches the gateway's output, and no request follows a redirect.

The gateway and the fictional backend are real processes. Between them,
`FaultyBackend` answers badly on demand, with fictional markers at both ends of
the body, because an error text shortens the middle.
"""

from __future__ import annotations

import json
import re
import socket
import subprocess
import sys
import urllib.error
import urllib.request

import pytest
from mcp import Client
from mcp.shared.exceptions import MCPError

from conftest import (
    DEV_ARGS, NO_CHECKS, NOTICE, OTHER, QUICK_CHECKS, Proc, assert_only_the_notice, base_env, config_text, free_port,
    new_key, run_gateway, services_health, start_backend, wait_for_health, wait_until,
)
from faulty_backend import Fault, FaultyBackend

pytestmark = pytest.mark.anyio

HEAD, TAIL = "ZEBRAHEAD", "ZEBRATAIL"
FILLER = "fictional text " * 20
WRITE_TOOL, READ_TOOL = "training_exercise_progression", "training_session_summary"
RESOURCE = "notes://methodology/example-rules.md"
ARGUMENT = "ZEBRAARGUMENT"
# What follows the message of every failed call (ADR 011).
DETAIL = f"\n\nBackend: training\n\n{NOTICE}"
# Written out, not imported: the owner approved these exact words.
UNKNOWN_OUTCOME = "Não sei se a ação foi concluída. Confira antes de repetir."

BODIES = {
    "cut": f'{{"{HEAD}": "{FILLER}", "result": "{TAIL}',
    "not_mcp": f'{{"{HEAD}": "{FILLER}", "note": "{TAIL}"}}',
    "html": f"<{HEAD}><p>{FILLER}</p>{TAIL}",
    "text": f"{HEAD} {FILLER} {TAIL}",
}


def as_json(body: str) -> Fault:
    return Fault(body=body.encode(), headers={"Content-Type": "application/json"})


def as_events(body: str, event: str = "message") -> Fault:
    return Fault(body=f"event: {event}\ndata: {body}\n\n".encode(), headers={"Content-Type": "text/event-stream"})


FAULTS = {f"{name}-{frame.__name__[3:]}": frame(body) for name, body in BODIES.items() for frame in (as_json, as_events)}
FAULTS["html-own_type"] = Fault(body=BODIES["html"].encode(), headers={"Content-Type": "text/html"})
FAULTS["marker-in_type"] = Fault(body=b"x", headers={"Content-Type": f"text/{HEAD}"})
FAULTS["marker-in_event_name"] = as_events("{}", event=HEAD)

OPERATIONS = {
    "write": ("tools/call", "exercise_progression", f"{UNKNOWN_OUTCOME} (request "),
    "read": ("tools/call", "session_summary", "Backend error (request "),
    "resource": ("resources/read", RESOURCE, "Backend error (request "),
    "prompt": ("prompts/get", "weekly_review", "Backend error (request "),
}


async def run(url: str, operation: str, *, in_full: bool = False) -> str:
    """The text the client reads: the first block of a tool result, or with `in_full` all of them."""
    async with Client(url, mode="auto") as client:
        if operation in ("write", "read"):
            arguments = {"exercise": ARGUMENT} if operation == "write" else {}
            result = await client.call_tool(WRITE_TOOL if operation == "write" else READ_TOOL, arguments)
            return "\n\n".join(block.text for block in result.content) if in_full else result.content[0].text
        try:
            if operation == "resource":
                return (await client.read_resource(RESOURCE)).contents[0].text
            return (await client.get_prompt("training_weekly_review", {"focus": ARGUMENT})).messages[0].content.text
        except MCPError as exc:
            return exc.error.message


def request_id_of(text: str) -> str:
    """The number in the answer of a failed call, which ends with the backend's name and notice."""
    assert text.endswith(DETAIL)
    return re.search(r"\(request ([0-9a-f]{32})\)$", text.removesuffix(DETAIL)).group(1)


class Gateway:
    def __init__(self, proc: Proc, port: int, backend: FaultyBackend, key: str):
        self.proc, self.backend, self.key = proc, backend, key
        self.url = f"http://127.0.0.1:{port}/mcp"
        self._out = self._err = 0

    def reset(self) -> None:
        self.backend.reset()
        self._out, self._err = len(self.proc.stdout()), len(self.stderr_all())

    def stderr_all(self) -> str:
        return self.proc.err_path.read_text("utf-8", "replace")

    def output(self) -> tuple[str, str]:
        """stdout and stderr since the last reset."""
        return self.proc.stdout()[self._out:], self.stderr_all()[self._err:]


def final_output(proc: Proc) -> str:
    """Everything a stopped process wrote."""
    return proc.out_path.read_text("utf-8", "replace") + proc.err_path.read_text("utf-8", "replace")


def assert_no_content(text: str, *, key: str | None = None, port: int | None = None) -> None:
    lowered = text.lower()  # the SDK lowers a content type before it logs it
    for hidden in (HEAD, TAIL, ARGUMENT, "fictional text", "notes://", "eyJ", "http://", "elsewhere", "/moved"):
        assert hidden.lower() not in lowered, f"{hidden} reached the output:\n{text}"
    for hidden in (key, f":{port}" if port else None):
        assert hidden is None or hidden not in text


@pytest.fixture(scope="module", params=["modern", "legacy"])
def shared(request, tmp_path_factory):
    folder, key = tmp_path_factory.mktemp(request.param), new_key()
    real, real_port = start_backend(folder, key)
    faulty = FaultyBackend(real_port, legacy=request.param == "legacy")
    proc, port = run_gateway(folder, config_text(faulty.port), key, *DEV_ARGS, times=NO_CHECKS)
    try:
        wait_for_health(port, proc)
        yield Gateway(proc, port, faulty, key)
    finally:
        proc.stop()
        faulty.stop()
        real.stop()


@pytest.fixture
def gateway(shared):
    shared.reset()
    return shared


@pytest.fixture(scope="module")
def real_backend(tmp_path_factory):
    key = new_key()
    proc, port = start_backend(tmp_path_factory.mktemp("real"), key)
    yield port, key
    proc.stop()


@pytest.fixture
def startup(tmp_path, real_backend):
    """Start a gateway against a faulty backend: it starts, with only the notice tool of that backend."""
    real_port, key = real_backend
    faulty = FaultyBackend(real_port)

    async def starts(state: str, reason: str, config: str | None = None) -> str:
        proc, port = run_gateway(tmp_path, config or config_text(faulty.port), key, *DEV_ARGS, times=QUICK_CHECKS)
        try:
            shown = await assert_only_the_notice(proc, port, faulty, state, reason)
        finally:
            proc.stop()
        assert_no_content(shown + final_output(proc), key=key, port=faulty.port)
        return shown

    starts.backend = faulty
    yield starts
    faulty.stop()


# --- 1. What a backend sends stays out of the output ---


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize("fault", FAULTS)
async def test_a_bad_answer_is_reported_without_its_content(gateway, fault, operation):
    method, name, expected = OPERATIONS[operation]
    gateway.backend.faults[method] = FAULTS[fault]
    text = await run(gateway.url, operation, in_full=True)
    out, err = gateway.output()
    assert_no_content(out + err, key=gateway.key, port=gateway.backend.port)
    assert text.startswith(expected)
    # Whoever operates the gateway sees the failure: backend, type and the number the client got.
    request_id = request_id_of(text)
    assert re.search(rf"WARNING mcp_gateway backend call failed backend=training request={request_id} status=200 "
                     r"error=mcp\.\S*MCPError$", err, re.M), err
    audited = [json.loads(line) for line in out.splitlines()]
    assert [(line["outcome"], line["request_id"]) for line in audited if line["event"] == "mcp.call"] == [
        ("backend_error", request_id)]
    # One send: the gateway does not try again.
    assert [seen.name for seen in gateway.backend.sent(method)] == [name]


@pytest.mark.parametrize("fault", ["cut-json", "not_mcp-events"])
async def test_the_sdk_line_names_the_backend_and_the_error_type(gateway, fault):
    gateway.backend.faults["tools/call"] = FAULTS[fault]
    text = await run(gateway.url, "read")
    request_id = re.search(r"\(request ([0-9a-f]{32})\)$", text).group(1)
    _, err = gateway.output()
    assert re.search(rf"ERROR mcp\.client\.streamable_http \S+ backend=training request={request_id} "
                     r"error=pydantic_core\S*\.ValidationError$", err, re.M), err


NOT_READ = r"the check failed with mcp\.\S*MCPError"


@pytest.mark.parametrize("fault", [f"{body}-{frame}" for body in BODIES for frame in ("json", "events")])
async def test_a_bad_list_leaves_only_the_notice_without_its_content(startup, fault):
    startup.backend.faults["tools/list"] = FAULTS[fault]
    shown = await startup("not answering yet", NOT_READ)
    assert re.search(r"backend call failed backend=training request=[0-9a-f]{32} status=200 "
                     r"error=mcp\.\S*MCPError", shown)


@pytest.mark.parametrize("frame", ["json", "events"])
@pytest.mark.parametrize("method", ["server/discover", "resources/list", "resources/templates/list", "prompts/list"])
async def test_other_start_requests_keep_the_content_out(startup, method, frame):
    startup.backend.faults[method] = FAULTS[f"not_mcp-{frame}"]
    if method == "server/discover":
        startup.backend.faults["initialize"] = FAULTS[f"not_mcp-{frame}"]
    await startup("not answering yet", r"the check failed with \S+")


async def test_a_list_that_never_ends_is_a_backend_failure(startup):
    """The gateway raises this error itself, but the backend is the cause."""
    body = (b'{"jsonrpc": "2.0", "id": REQUEST_ID, "result": {"resultType": "complete", "ttlMs": 0, '
            b'"cacheScope": "private", "tools": [], "nextCursor": "more"}}')
    startup.backend.faults["tools/list"] = Fault(body=body, headers={"Content-Type": "application/json"})
    shown = await startup("not answering yet", r"the check failed with mcp_gateway\.backend\.BackendFailure")
    methods = [seen.method for seen in startup.backend.seen]
    first = methods[:methods.index("server/discover", 1)]  # the requests of the first check
    assert first.count("tools/list") == 50
    assert re.search(r"WARNING mcp_gateway backend call failed backend=training request=[0-9a-f]{32} status=200 "
                     r"error=mcp_gateway\.backend\.BackendFailure$", shown, re.M), shown
    assert "unexpected gateway error" not in shown


async def test_a_missing_tool_isolates_the_backend(startup):
    body = (b'{"jsonrpc": "2.0", "id": REQUEST_ID, "result": {"resultType": "complete", "ttlMs": 0, "cacheScope": '
            b'"private", "tools": [{"name": "session_summary", "description": "ZEBRAHEAD", "inputSchema": '
            b'{"type": "object"}}]}}')
    startup.backend.faults["tools/list"] = Fault(body=body, headers={"Content-Type": "application/json"})
    await startup("isolated", r"backend 'training' does not offer configured tools \['cycle_state', .*\]")


# Counts the checks in a file, so that a test can wait for a repeated one.
COUNTED = """
from mcp_gateway import backend
counted = backend.BackendClient.discover
async def discover(self, request_id):
    with open(r"FILE", "a") as file:
        file.write(self.config.name + " ")
    return await counted(self, request_id)
backend.BackendClient.discover = discover
"""


def wait_for_repeated_checks(path, name: str) -> None:
    wait_until(lambda: path.exists() and path.read_text().split().count(name) >= 3)  # the second one is over


@pytest.mark.parametrize("scheme, reason", [
    ("notes", "backend 'other' offers a resource URI scheme that belongs to 'training'"),
    (HEAD, "it offers resources with a URI scheme that is not in its 'resource_schemes'; they are left out"),
])
async def test_a_resource_scheme_from_a_backend_is_not_printed(tmp_path, real_backend, scheme, reason):
    """Two backends, one with a URI scheme it did not declare: the log names the backends, not the scheme."""
    real_port, key = real_backend
    offer = f"""
from mcp_gateway import backend
import mcp_types as types
real = backend.BackendClient.discover
async def discover(self, request_id):
    if self.config.name == "training":
        return await real(self, request_id)
    return backend.BackendSnapshot(tools=[types.Tool(name="search", input_schema={{"type": "object"}})],
                                   resources=[types.Resource(name="a", uri="{scheme}://a")])
backend.BackendClient.discover = discover
""" + COUNTED.replace("FILE", str(tmp_path / "checks"))
    config = config_text(real_port).replace("[clients.local-dev]", OTHER.replace("PORT", "1") + "[clients.local-dev]")
    config = config.replace('scopes = ["training:read"]\n', 'scopes = ["training:read", "other:read"]\n').replace(
        '"training_cycle_state"]', '"training_cycle_state", "other_search"]')
    proc, port = run_gateway(tmp_path, config, key, *DEV_ARGS, times=QUICK_CHECKS, patch=offer,
                             env_extra={"GATEWAY_KEY_OTHER": new_key()})
    try:
        wait_for_health(port, proc)
        async with Client(f"http://127.0.0.1:{port}/mcp", mode="auto") as client:
            uris = [str(resource.uri) for resource in (await client.list_resources()).resources]
            names = {tool.name for tool in (await client.list_tools()).tools}
            assert not (await client.call_tool(READ_TOOL, {})).is_error  # the first backend works as always
            with pytest.raises(MCPError) as caught:
                await client.read_resource(f"{HEAD}://a")
            assert caught.value.error.message == "Resource not found"
            assert not (await client.call_tool("training_constraints", {})).is_error
            wait_for_repeated_checks(tmp_path / "checks", "other")
            other = await client.call_tool("other_search", {})
            assert other.is_error and other.content[0].text.startswith("Serviço indisponível. Nada foi enviado.") is (
                scheme == "notes")  # isolated; with an undeclared scheme the rest of the backend is used
            shown = client.instructions + "".join(block.text for block in other.content)
        health = services_health(port)
    finally:
        proc.stop()
    assert uris == [RESOURCE] and {READ_TOOL, "other_search"} <= names
    assert health == (503, '{"status":"degraded","affected":1}')
    assert final_output(proc).count(reason) == 1
    assert HEAD.lower() not in (final_output(proc) + shown).lower()


# --- 2. No request follows a redirect ---


def redirect(status: int, location: str | None, *, after_backend: bool = False, only_path: str | None = "/mcp",
             body: bytes = b"") -> Fault:
    headers = {"Location": location} if location else {}
    if body:
        headers["Content-Type"] = "application/json"
    return Fault(status=status, headers=headers, after_backend=after_backend, only_path=only_path, body=body)


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
async def test_a_redirect_is_not_followed_and_its_address_is_not_logged(gateway, status, operation):
    method, name, expected = OPERATIONS[operation]
    gateway.backend.faults[method] = redirect(status, "/moved", after_backend=True)
    text = await run(gateway.url, operation, in_full=True)
    # The backend did the work once, before it answered with the redirect.
    assert [(seen.path, seen.name) for seen in gateway.backend.sent(method)] == [("/mcp", name)]
    assert text.startswith(expected)
    out, err = gateway.output()
    assert_no_content(out + err, key=gateway.key, port=gateway.backend.port)
    request_id = request_id_of(text)
    assert f"backend=training request={request_id} status={status} error=mcp_gateway.backend.BackendRedirect" in err


@pytest.mark.parametrize("status", [302, 307])
async def test_a_redirect_to_another_host_does_not_log_its_address(gateway, status):
    gateway.backend.faults["tools/call"] = redirect(status, "http://elsewhere.example.invalid/mcp")
    assert (await run(gateway.url, "write")).startswith(UNKNOWN_OUTCOME)
    out, err = gateway.output()
    assert_no_content(out + err, key=gateway.key, port=gateway.backend.port)


async def test_a_redirect_without_a_location_is_not_read_as_a_result(gateway):
    """The SDK reads the body of such an answer; a valid one would look like success."""
    body = (b'{"jsonrpc": "2.0", "id": REQUEST_ID, "result": {"resultType": "complete", "ttlMs": 0, '
            b'"cacheScope": "private", "contents": [{"uri": "notes://a", "text": "done"}]}}')
    gateway.backend.faults["resources/read"] = redirect(307, None, body=body)
    assert (await run(gateway.url, "resource")).startswith("Backend error (request ")
    assert len(gateway.backend.sent("resources/read")) == 1


async def test_a_redirect_that_leaves_the_call_waiting_is_not_a_timeout(tmp_path, real_backend):
    """The body answers another id, so the SDK waits until the time runs out."""
    real_port, key = real_backend
    faulty = FaultyBackend(real_port)
    proc, port = run_gateway(tmp_path, config_text(faulty.port).replace("timeout_seconds = 20", "timeout_seconds = 5"),
                             key, *DEV_ARGS)
    try:
        wait_for_health(port, proc)
        faulty.faults["resources/read"] = redirect(307, None, body=b'{"jsonrpc": "2.0", "id": 987654, "result": {}}')
        text = await run(f"http://127.0.0.1:{port}/mcp", "resource")
    finally:
        proc.stop()
        faulty.stop()
    call = [json.loads(line) for line in proc.out_path.read_text("utf-8").splitlines()][-1]
    assert call["duration_ms"] >= 4000  # it did run out of time
    assert text.startswith("Backend error (request ") and call["outcome"] == "backend_error"


async def test_a_resumed_event_stream_does_not_follow_a_redirect(gateway):
    gateway.backend.faults["tools/call"] = Fault(
        body=b"id: 1\nretry: 10\ndata:\n\n", headers={"Content-Type": "text/event-stream"})
    gateway.backend.faults["GET"] = redirect(307, "/moved")
    assert (await run(gateway.url, "write")).startswith(UNKNOWN_OUTCOME)
    assert "/moved" not in [seen.path for seen in gateway.backend.seen]
    out, err = gateway.output()
    assert_no_content(out + err, key=gateway.key, port=gateway.backend.port)


REDIRECTED = "its configured URL answers with a redirect. Configure the URL that answers directly"


@pytest.mark.parametrize("method", ["server/discover", "tools/list", "resources/list", "prompts/list"])
@pytest.mark.parametrize("status", [302, 307, 308])
async def test_a_redirect_at_start_isolates_the_backend_and_says_why(startup, status, method):
    startup.backend.faults[method] = redirect(status, "/moved")
    await startup("isolated", REDIRECTED)
    assert "/moved" not in [seen.path for seen in startup.backend.seen]


async def test_a_wrong_path_is_not_reported_as_a_redirect(startup):
    shown = await startup("not answering yet", r"the check failed with \S+",
                          config_text(startup.backend.port).replace("/mcp\"", "/wrong\""))
    assert " status=404" in shown and "redirect" not in shown


async def test_a_trailing_slash_that_redirects_isolates_the_backend(startup):
    """The fictional backend serves /mcp and answers /mcp/ with a redirect, as many servers do."""
    await startup("isolated", REDIRECTED, config_text(startup.backend.port).replace("/mcp\"", "/mcp/\""))


# --- 3. Protection: normal answers and unexpected errors ---


@pytest.mark.parametrize("operation", OPERATIONS)
async def test_a_normal_answer_still_works(gateway, operation):
    method, name, _ = OPERATIONS[operation]
    text = await run(gateway.url, operation)
    assert "(request " not in text and text
    assert [seen.name for seen in gateway.backend.sent(method)] == [name]
    _, err = gateway.output()
    assert err == ""


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize("status", [401, 404, 500, 503])
async def test_a_failing_backend_gets_one_request(gateway, status, operation):
    method, name, expected = OPERATIONS[operation]
    gateway.backend.faults[method] = Fault(status=status)
    text = await run(gateway.url, operation)
    assert text.startswith(expected)
    assert [seen.name for seen in gateway.backend.sent(method)] == [name]


@pytest.mark.parametrize("status", [401, 403, 404, 500, 502, 503])
async def test_the_failure_line_has_the_http_status(gateway, status):
    """A wrong key (401) must not look like a broken backend."""
    body = json.dumps({HEAD: TAIL}).encode()
    gateway.backend.faults["tools/call"] = Fault(status, body, {"Content-Type": "application/json"})
    await run(gateway.url, "read")
    _, err = gateway.output()
    assert_no_content(err, key=gateway.key, port=gateway.backend.port)
    assert re.search(rf"backend call failed backend=training request=[0-9a-f]{{32}} status={status} error=\S+$", err,
                     re.M), err


async def test_a_call_without_an_answer_has_no_status(gateway):
    """The older protocol generation gets a 200 to its handshake first; it says nothing about the call."""
    gateway.backend.faults["tools/call"] = Fault(drop=True)
    assert (await run(gateway.url, "read")).startswith("Backend error (request ")
    _, err = gateway.output()
    assert re.search(r"backend call failed backend=training request=[0-9a-f]{32} error=\S+$", err, re.M), err


async def test_a_redirected_notification_does_not_spoil_a_write_that_worked(gateway):
    """Only the older protocol generation sends a notification, before the call."""
    gateway.backend.faults["notifications/initialized"] = redirect(307, "/moved")
    text = await run(gateway.url, "write")
    out, _ = gateway.output()
    assert len(gateway.backend.sent("notifications/initialized")) == (1 if gateway.backend.legacy else 0)
    assert len(gateway.backend.sent("tools/call")) == 1
    assert UNKNOWN_OUTCOME not in text
    assert [line["outcome"] for line in map(json.loads, out.splitlines()) if line["event"] == "mcp.call"] == ["ok"]


WRAPPER = """
import logging, sys, threading, warnings
import mcp_gateway.safe_logging as safe_logging
import mcp_gateway.cli as cli, mcp_gateway.policy as policy, mcp_gateway.backend as backend
try:
    import mcp_gateway.services as services
except ImportError:
    services = cli  # before ADR 011 the start built the catalog there
import mcp.server.streamable_http_manager as manager
def broken(*args, **kwargs):
    raise RuntimeError("ZEBRAHEAD fictional text ZEBRATAIL")
def broken_format(self, record):
    raise RuntimeError("ZEBRAHEAD fictional text ZEBRATAIL")
def hooked(*args, **kwargs):
    if case == "thread":
        thread = threading.Thread(target=broken)
        thread.start()
        thread.join()
    elif case == "finalizer":
        type("Finalized", (), {"__del__": broken})()
    else:
        kept, safe_logging.ContentFreeFormatter.format = safe_logging.ContentFreeFormatter.format, broken_format
        logging.getLogger("library").error("ZEBRAHEAD %s", "ZEBRATAIL")
        safe_logging.ContentFreeFormatter.format = kept
    return original(*args, **kwargs)
async def keyless(self, *args, **kwargs):
    self._key = None
    return await real_call(self, *args, **kwargs)
def warned(*args, **kwargs):
    warnings.warn("ZEBRAHEAD fictional text ZEBRATAIL")
    return original(*args, **kwargs)
original, real_call = services.build_catalog, backend.BackendClient.call_tool
{patch}
sys.exit(cli.main(sys.argv[1:]))
"""


def run_patched(folder, backend_port: int, key: str, patch: str) -> tuple[Proc, int]:
    port, config = free_port(), folder / "patched.toml"
    config.write_text(config_text(backend_port), "utf-8")
    return Proc([sys.executable, "-c", WRAPPER.replace("{patch}", patch), "--config", str(config), "--port", str(port),
                 *DEV_ARGS], base_env(GATEWAY_KEY_TRAINING=key), folder, "patched"), port


@pytest.mark.parametrize("patch, trigger", [
    ("policy.ClientView.tools = broken", "list"),
    ("backend.BackendClient.call_tool = broken", "call"),
])
async def test_an_unexpected_error_in_a_request_stays_visible(tmp_path, real_backend, patch, trigger):
    real_port, key = real_backend
    proc, port = run_patched(tmp_path, real_port, key, patch)
    try:
        wait_for_health(port, proc)
        async with Client(f"http://127.0.0.1:{port}/mcp", mode="auto") as client:
            if trigger == "list":
                with pytest.raises(MCPError):
                    await client.list_tools()
            else:
                assert (await client.call_tool(WRITE_TOOL, {})).content[0].text.startswith(UNKNOWN_OUTCOME)
    finally:
        proc.stop()
    output = final_output(proc)
    assert_no_content(output, key=key)
    assert re.search(r" ERROR \S+ .*error=RuntimeError$", output, re.M), output
    assert re.search(r"^    at __main__\.broken:\d+$", output, re.M), output
    if trigger == "call":
        assert re.search(r"unexpected gateway error backend=training request=[0-9a-f]{32} error=RuntimeError", output)


def test_an_unexpected_error_at_start_stays_visible(tmp_path, real_backend):
    real_port, key = real_backend
    proc, _ = run_patched(tmp_path, real_port, key, "services.build_catalog = broken")
    try:
        assert proc.popen.wait(timeout=30) == 1
    finally:
        proc.stop()
    assert_no_content(final_output(proc), key=key)
    assert "ERROR mcp_gateway unexpected gateway error error=RuntimeError" in final_output(proc)
    assert re.search(r"^    at __main__\.broken:\d+$", final_output(proc), re.M)


def test_a_failed_application_start_stays_visible(tmp_path, real_backend):
    """Starlette puts the whole traceback in the text of this line."""
    real_port, key = real_backend
    proc, _ = run_patched(tmp_path, real_port, key, "manager.StreamableHTTPSessionManager.run = broken")
    try:
        proc.popen.wait(timeout=30)
    finally:
        proc.stop()
    assert_no_content(final_output(proc), key=key)
    assert re.search(r"ERROR uvicorn\.error \S+ error=RuntimeError$", final_output(proc), re.M), final_output(proc)


@pytest.mark.parametrize("case, line", [
    ("thread", " ERROR mcp_gateway unexpected gateway error error=RuntimeError\n"),
    ("finalizer", " ERROR mcp_gateway unexpected gateway error error=RuntimeError\n"),
    ("formatter", "mcp-gateway: a log line could not be written\n"),
])
def test_errors_outside_a_request_show_no_content(tmp_path, real_backend, case, line):
    """Python prints the text of these by itself, around `logging`."""
    real_port, key = real_backend
    proc, port = run_patched(tmp_path, real_port, key, f"case = '{case}'; services.build_catalog = hooked")
    try:
        wait_for_health(port, proc)
    finally:
        proc.stop()
    assert_no_content(final_output(proc), key=key)
    assert line in final_output(proc).replace("\r\n", "\n")


async def test_an_error_in_the_gateways_own_client_code_shows_its_place(tmp_path, real_backend):
    """The signature fails, not the backend: an ERROR with the code location, and the same answer."""
    real_port, key = real_backend
    proc, port = run_patched(tmp_path, real_port, key, "backend.BackendClient.call_tool = keyless")
    try:
        wait_for_health(port, proc)
        async with Client(f"http://127.0.0.1:{port}/mcp", mode="auto") as client:
            text = (await client.call_tool(WRITE_TOOL, {"exercise": ARGUMENT})).content[0].text
    finally:
        proc.stop()
    output = final_output(proc)
    assert text.startswith(UNKNOWN_OUTCOME)
    assert_no_content(output, key=key)
    request_id = re.search(r"\(request ([0-9a-f]{32})\)$", text).group(1)
    assert re.search(rf"ERROR mcp_gateway unexpected gateway error backend=training request={request_id} "
                     r"error=\S*TypeError$", output, re.M), output
    assert re.search(r"^    at mcp_gateway\.assertion\.sign:\d+$", output, re.M), output
    assert "backend call failed" not in output


async def test_an_error_in_the_gateways_own_client_code_at_start_is_not_blamed_on_the_backend(tmp_path, real_backend):
    real_port, key = real_backend
    faulty = FaultyBackend(real_port)
    proc, port = run_gateway(tmp_path, config_text(faulty.port), key, *DEV_ARGS, times=QUICK_CHECKS, patch="""
import mcp_gateway.cli as cli
cli.load_backend_keys = lambda config: {'training': None}
""" + COUNTED.replace("FILE", str(tmp_path / "checks")))
    try:
        wait_for_health(port, proc)
        wait_for_repeated_checks(tmp_path / "checks", "training")
        async with Client(f"http://127.0.0.1:{port}/mcp", mode="auto") as client:
            assert [tool.name for tool in (await client.list_tools()).tools] == ["training_constraints"]
            text = "\n\n".join(block.text for block in (await client.call_tool(READ_TOOL, {})).content)
            shown = text + client.instructions
        health = services_health(port)
    finally:
        proc.stop()
        faulty.stop()
    output = final_output(proc)
    assert_no_content(output + shown + health[1], key=key)
    assert text.startswith("Serviço indisponível. Nada foi enviado. (request ") and health[0] == 503
    assert faulty.seen == []  # the signature fails, so nothing is sent
    assert re.search(r"backend is not answering yet: the error is in the gateway: \S*TypeError at "
                     r"mcp_gateway\.assertion\.sign:\d+ backend=training", output), output
    assert re.search(r"^    at mcp_gateway\.assertion\.sign:\d+$", output, re.M), output
    assert "the check failed" not in output and "backend call failed" not in output


def test_a_python_warning_shows_its_type_only(tmp_path, real_backend):
    real_port, key = real_backend
    proc, port = run_patched(tmp_path, real_port, key, "services.build_catalog = warned")
    try:
        wait_for_health(port, proc)
    finally:
        proc.stop()
    assert_no_content(final_output(proc), key=key)
    assert "WARNING mcp_gateway python warning UserWarning at " in final_output(proc)


def test_an_occupied_port_is_reported(tmp_path, real_backend):
    real_port, key = real_backend
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        config = tmp_path / "taken.toml"
        config.write_text(config_text(real_port), "utf-8")
        proc = Proc([sys.executable, "-m", "mcp_gateway", "--config", str(config), "--port",
                     str(taken.getsockname()[1]), *DEV_ARGS], base_env(GATEWAY_KEY_TRAINING=key), tmp_path, "taken")
        try:
            assert proc.popen.wait(timeout=30) != 0
        finally:
            proc.stop()
    assert re.search(r"ERROR uvicorn\.error \S+ error=OSError\[\w*EADDRINUSE\]", final_output(proc)), final_output(proc)


def test_a_client_header_is_not_logged(gateway):
    request = urllib.request.Request(gateway.url, data=b"{}", method="POST",
                                     headers={"Content-Type": "application/json", "Host": f"{HEAD}.example.invalid"})
    with pytest.raises(urllib.error.HTTPError) as refused:
        urllib.request.urlopen(request, timeout=5)
    assert refused.value.code == 421
    out, err = gateway.output()
    assert_no_content(out + err)
    assert "WARNING mcp.server.transport_security" in err


OAUTH_ENV = {"GITHUB_CLIENT_ID": "example-client-id", "GITHUB_CLIENT_SECRET": "fictional-secret",
             "ALLOWED_GITHUB_USER_ID": "10000001", "GATEWAY_TOKEN_PEPPER": "x" * 40}


@pytest.mark.parametrize("mode", ["dev", "oauth"])
def test_every_handler_of_the_process_is_ours(tmp_path, real_backend, mode):
    """A library that adds its own handler would print around the formatter."""
    real_port, key = real_backend
    config = tmp_path / "handlers.toml"
    config.write_text(config_text(real_port), "utf-8")
    code = """
import logging, sys, uvicorn
import mcp_gateway.cli as cli
async def report(self):
    loggers = [logging.getLogger(), *(l for l in logging.Logger.manager.loggerDict.values() if isinstance(l, logging.Logger))]
    for log in loggers:
        for handler in log.handlers:
            if not isinstance(handler, logging.NullHandler):
                print(log.name, type(handler).__name__)
uvicorn.Server.serve = report
sys.exit(cli.main(sys.argv[1:]))
"""
    args = DEV_ARGS if mode == "dev" else ("--public-url", "https://gateway.example.invalid", "--auth-db",
                                           str(tmp_path / "auth" / "auth.db"))
    env = base_env(GATEWAY_KEY_TRAINING=key, **(OAUTH_ENV if mode == "oauth" else {}))
    done = subprocess.run([sys.executable, "-c", code, "--config", str(config), *args], text=True,
                          capture_output=True, timeout=60, env=env)
    expected = ["mcp_gateway.audit StreamHandler", "root _StderrHandler"]
    if mode == "oauth":  # the login events: a fixed name and an outcome
        expected.insert(1, "mcp_gateway.auth StreamHandler")
    assert sorted(done.stdout.splitlines()) == expected, done.stderr
