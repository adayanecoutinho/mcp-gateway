"""The gateway starts and stays useful while a backend is down (ADR 011). All real processes.

`training` is the fictional backend. `other` is a second copy of it with its own
audience and without notes. Each test takes one of them down for real.
"""

from __future__ import annotations

import json
import re
import sys
import threading
import time
import urllib.request

import mcp_types as types
import pytest
from mcp import Client
from mcp.shared.exceptions import MCPError

from conftest import (
    BACKEND_SCRIPT, DEV_ARGS, NO_CHECKS, NOTICE, OTHER, QUICK_CHECKS, Proc, base_env, config_text, free_port, new_key,
    run_gateway, services_health, wait_for_health, wait_for_port, wait_until,
)
from faulty_backend import Fault, FaultyBackend

pytestmark = pytest.mark.anyio

SECTION = "Fictional training data. Before planning"  # only in the backend's own instructions
RESTRICTION = "Fictional restriction: keep every fictional load at level 1."
UNKNOWN_OUTCOME = "Não sei se a ação foi concluída. Confira antes de repetir."
OTHER_NOTICE = "The other fictional backend is unavailable."
NOTHING_SENT = "Serviço indisponível. Nada foi enviado."
RESOURCE = "notes://methodology/example-rules.md"
BLOCKED = "training_weekly_cardio"  # configured, and not allowed to the client
HEALTHY, ONE_DOWN = (200, '{"status":"ok","affected":0}'), (503, '{"status":"degraded","affected":1}')

OTHER_BACKEND = f"""
import runpy, sys
from mcp.server.mcpserver import MCPServer
MCPServer.resource = lambda self, *args, **kwargs: lambda function: function
sys.path.insert(0, {str(BACKEND_SCRIPT.parent)!r})
import server
server.AUDIENCE, server.REQUIRED_SCOPE, server.INSTRUCTIONS = "other", "other:read", "The other fictional data."
server.main()
"""


def serve(folder, name: str, key: str, port: int) -> Proc:
    """Start one of the two fictional backends on a port that a test can use again."""
    program = [str(BACKEND_SCRIPT)] if name == "training" else ["-c", OTHER_BACKEND]
    serve.count = getattr(serve, "count", 0) + 1
    proc = Proc([sys.executable, *program, "--port", str(port)], base_env(EXAMPLE_BACKEND_KEY=key), folder,
                f"{name}-{serve.count}")
    wait_for_port(port, proc)
    return proc


def two_backends(training_port: int, other_port: int) -> str:
    text = config_text(training_port).replace("timeout_seconds = 20", "timeout_seconds = 5")
    other = OTHER.replace("PORT", str(other_port)).replace('"search"', '"cycle_state"')
    text = text.replace("[clients.local-dev]", other + "[clients.local-dev]")
    text = text.replace('\nscopes = ["training:read"]\n', '\nscopes = ["training:read", "other:read"]\n')
    return text.replace('"training_cycle_state"]', '"training_cycle_state", "other_cycle_state"]')


class Caller:
    """Calls the backend that stays up all the time, and keeps every answer that is not a success."""

    def __init__(self, url: str, tool: str = "other_cycle_state"):
        self.url, self.tool, self.done, self.wrong = url, tool, 0, []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def __enter__(self) -> Caller:
        self._thread.start()
        return self

    def __exit__(self, *_) -> None:
        self._stop.set()
        self._thread.join(20)

    def _run(self) -> None:
        import anyio

        async def loop() -> None:
            async with Client(self.url, mode="auto") as client:
                while not self._stop.is_set():
                    result = await client.call_tool(self.tool, {})
                    self.done += 1
                    if result.is_error:
                        self.wrong.append(result.content[0].text)
                    await anyio.sleep(0.05)

        try:
            anyio.run(loop)
        except BaseException as exc:  # noqa: BLE001 - the test must see it
            self.wrong.append(repr(exc))


async def look(url: str) -> tuple[str, dict[str, types.Tool]]:
    """Instructions and tools, as a new client reads them."""
    async with Client(url, mode="auto") as client:
        return client.instructions, {tool.name: tool for tool in (await client.list_tools()).tools}


async def call(url: str, name: str, arguments: dict | None = None) -> tuple[bool, list[str]]:
    async with Client(url, mode="auto") as client:
        result = await client.call_tool(name, arguments or {})
        return bool(result.is_error), [block.text for block in result.content]


async def refusal(url: str, name: str) -> str:
    async with Client(url, mode="auto") as client:
        with pytest.raises(MCPError) as caught:
            await client.call_tool(name, {})
        return caught.value.error.model_dump_json().replace(name, "<name>")


def health(port: int) -> tuple[int, bytes]:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as response:
        return response.status, response.read()


@pytest.fixture
def ground(tmp_path):
    """Ports and keys of the two backends, the processes a test starts, and their end."""

    class Ground:
        keys = {"training": new_key(), "other": new_key()}
        ports = {"training": free_port(), "other": free_port()}
        running: list = []

        def up(self, name: str, key: str | None = None) -> Proc:
            self.running.append(serve(tmp_path, name, key or self.keys[name], self.ports[name]))
            return self.running[-1]

        def gateway(self, config: str | None = None, *args: str, **options) -> tuple[Proc, str, int]:
            options.setdefault("times", QUICK_CHECKS)
            proc, port = run_gateway(tmp_path, config or two_backends(*self.ports.values()), self.keys["training"],
                                     *(args or DEV_ARGS),
                                     env_extra={"GATEWAY_KEY_OTHER": self.keys["other"], **options.pop("env", {})},
                                     **options)
            self.running.append(proc)
            wait_for_health(port, proc)
            return proc, f"http://127.0.0.1:{port}/mcp", port

    here = Ground()
    here.running = []
    yield here
    for proc in reversed(here.running):
        proc.stop()


async def test_a_backend_that_is_down_at_start_comes_back_without_a_restart(ground):
    ground.up("other")
    proc, url, port = ground.gateway()
    missing = await refusal(url, "no_such_tool")
    instructions, tools = await look(url)
    assert NOTICE in instructions and SECTION not in instructions
    assert set(tools) == {"training_constraints", "other_cycle_state"}
    assert tools["training_constraints"].description == NOTICE
    assert services_health(port) == ONE_DOWN
    # A client with an old list calls a tool it knows: an error, never an empty success.
    for name in ("training_constraints", "training_cycle_state"):
        failed, texts = await call(url, name)
        assert failed and texts[0].startswith(f"{NOTHING_SENT} (request ")
        assert texts[1:] == [f"Backend: training\n\n{NOTICE}"]
    async with Client(url, mode="auto") as client:
        with pytest.raises(MCPError) as caught:
            await client.read_resource(RESOURCE)
        assert caught.value.error.message.startswith(NOTHING_SENT) and NOTICE in caught.value.error.message
    # What is not allowed looks like what does not exist, now and after the return.
    assert await refusal(url, BLOCKED) == missing

    with Caller(url) as caller:
        ground.up("training")
        wait_until(lambda: services_health(port) == HEALTHY)
        # A client that knows only the notice tool gets the real answer.
        failed, texts = await call(url, "training_constraints")
        assert not failed and texts[0].startswith(RESTRICTION)
        instructions, tools = await look(url)
    assert caller.done and caller.wrong == []
    assert NOTICE not in instructions and SECTION in instructions
    assert "training_session_summary" in tools and NOTICE not in tools["training_constraints"].description
    assert await refusal(url, BLOCKED) == missing
    states = re.findall(r"mcp_gateway (backend is .*?) backend=training", proc.output())
    assert len(states) == 2 and states[0].startswith("backend is not answering yet: the check failed with ")
    assert states[1] == "backend is active"


async def test_a_backend_that_falls_in_use_leaves_the_other_working(ground):
    training = ground.up("training")
    ground.up("other")
    proc, url, port = ground.gateway(times=(2.0, 0.3, 60.0))
    assert SECTION in (await look(url))[0]
    with Caller(url) as caller:
        training.stop()
        # The first call that fails, before any check marks the backend.
        failed, texts = await call(url, "training_constraints")
        assert failed and texts[0].startswith(UNKNOWN_OUTCOME)  # it does not declare itself read-only
        assert texts[1:] == [f"Backend: training\n\n{NOTICE}"]
        wait_until(lambda: services_health(port) == ONE_DOWN)
        assert health(port) == (200, b'{"status":"ok"}')
        instructions, tools = await look(url)
        assert NOTICE in instructions and SECTION not in instructions
        assert set(tools) >= {"training_constraints", "training_session_summary", "other_cycle_state"}  # the last list
        assert tools["training_constraints"].description.startswith(NOTICE)
        # Its calls are still tried, and one that fails while the checks are quiet has its own line.
        failed, texts = await call(url, "training_cycle_state")
        request_id = re.search(r"\(request ([0-9a-f]{32})\)$", texts[0]).group(1)
        assert failed and texts[0].startswith(UNKNOWN_OUTCOME)
        assert re.search(rf"backend call failed backend=training request={request_id} ", proc.output())
        ground.up("training")
        wait_until(lambda: services_health(port) == HEALTHY)
        instructions, tools = await look(url)
        assert NOTICE not in instructions and SECTION in instructions
        assert NOTICE not in tools["training_constraints"].description
        assert (await call(url, "training_constraints"))[1][0].startswith(RESTRICTION)
    assert caller.done and caller.wrong == []
    assert len(re.findall(r"backend is down: ", proc.output())) == 1


async def test_a_key_that_changes_isolates_an_active_backend(ground):
    training, other_key = ground.up("training"), new_key()
    ground.up("other")
    proc, url, port = ground.gateway()
    assert SECTION in (await look(url))[0]
    with Caller(url) as caller:
        training.stop()
        ground.up("training", other_key)
        wait_until(lambda: "backend is isolated" in proc.output())
        instructions, tools = await look(url)
        assert NOTICE in instructions and SECTION not in instructions
        assert set(tools) == {"training_constraints", "other_cycle_state"}
        assert (await call(url, "training_cycle_state"))[1][0].startswith(NOTHING_SENT)
        assert services_health(port) == ONE_DOWN
    assert caller.done and caller.wrong == []
    log = proc.output()
    assert re.search(r"backend is isolated: it refused the gateway's key or scopes backend=training request=\S+ "
                     r"status=401$", log, re.M), log
    assert ground.keys["training"] not in log and other_key not in log


async def test_the_other_backend_can_fall_too(ground):
    ground.up("training")
    other = ground.up("other")
    _, url, port = ground.gateway()
    with Caller(url, "training_session_summary") as caller:
        other.stop()
        failed, texts = await call(url, "other_cycle_state")
        assert failed and texts[1:] == [f"Backend: other\n\n{OTHER_NOTICE}"]
        wait_until(lambda: services_health(port) == ONE_DOWN)
        instructions, _ = await look(url)
        assert OTHER_NOTICE in instructions and SECTION in instructions and NOTICE not in instructions
        ground.up("other")
        wait_until(lambda: services_health(port) == HEALTHY)
        assert OTHER_NOTICE not in (await look(url))[0] and not (await call(url, "other_cycle_state"))[0]
    assert caller.done and caller.wrong == []


@pytest.mark.parametrize("steps", [(0, 1, 2, 3, 0), (3, 2, 1)], ids=["in_use", "at_start"])
def test_health_does_not_depend_on_how_many_backends_are_down(ground, tmp_path, steps):
    """Three backends; a file says how many of them do not answer."""
    down = tmp_path / "down"
    down.write_text(str(steps[0]))
    third = OTHER.replace("PORT", "1").replace("other", "third").replace("OTHER", "THIRD")
    config = two_backends(1, 1).replace("[clients.local-dev]", third + "[clients.local-dev]")
    proc, _, port = ground.gateway(config, env={"GATEWAY_KEY_THIRD": new_key()}, patch=f"""
from mcp_gateway import backend
import mcp_types as types
async def discover(self, request_id):
    with open(r"{down}") as file:
        if ("training", "other", "third").index(self.config.name) < int(file.read() or 0):
            raise backend.BackendFailure()
    return backend.BackendSnapshot(
        tools=[types.Tool(name=name, input_schema={{"type": "object"}}) for name in self.config.tools],
        prompts=[types.Prompt(name=name) for name in self.config.prompts])
backend.BackendClient.discover = discover
""")
    for count in steps:
        down.write_text(str(count))
        expected = (503, f'{{"status":"degraded","affected":{count}}}') if count else HEALTHY
        wait_until(lambda expected=expected: services_health(port) == expected)
        assert health(port) == (200, b'{"status":"ok"}')


async def test_both_backends_down_from_the_start(ground):
    proc, url, port = ground.gateway()
    time.sleep(1)  # some checks more
    assert health(port) == (200, b'{"status":"ok"}')
    assert services_health(port) == (503, '{"status":"degraded","affected":2}')
    instructions, tools = await look(url)
    assert set(tools) == {"training_constraints", "other_cycle_state"}
    assert instructions.index(NOTICE) < instructions.index(OTHER_NOTICE)


async def test_a_backend_that_accepts_and_never_answers_does_not_hold_the_start(ground):
    """The configuration allows 60 seconds for a call; the start does not wait for that."""
    held = threading.Barrier(2)  # nobody else comes, so the answer waits
    ground.up("training")
    silent = FaultyBackend(ground.ports["training"])
    silent.faults["server/discover"] = Fault(together=held)
    ground.up("other")
    started = time.monotonic()
    config = two_backends(silent.port, ground.ports["other"]).replace("timeout_seconds = 5", "timeout_seconds = 60")
    try:
        _, url, port = ground.gateway(config, times=NO_CHECKS)
        assert time.monotonic() - started < 15
        assert (await call(url, "other_cycle_state"))[0] is False
        assert services_health(port) == ONE_DOWN
    finally:
        held.abort()
        silent.stop()


async def test_an_error_in_the_checks_does_not_stop_the_gateway(ground):
    ground.up("training")
    broken = """
real, calls = services.build_catalog, []
def broken(*args):
    calls.append(1)
    if len(calls) > 1:
        raise RuntimeError("ZEBRAMARKER")
    return real(*args)
services.build_catalog = broken
"""
    proc, url, port = ground.gateway(config_text(ground.ports["training"]), times=(0.3, 0.3, 1.5), patch=broken)
    assert services_health(port) == HEALTHY
    wait_until(lambda: services_health(port) == ONE_DOWN)  # no check finishes any more
    assert (await call(url, "training_constraints"))[1][0].startswith(RESTRICTION)
    assert proc.output().count("unexpected gateway error error=RuntimeError") == 1
    assert "ZEBRAMARKER" not in proc.output()


async def test_the_private_listener_guards_the_state_of_the_backends(ground):
    token = new_key()
    args = ("--private-no-auth", "--private-client", "local-dev")
    _, _, port = ground.gateway(None, *args, env={"GATEWAY_PRIVATE_TOKEN": token})
    assert services_health(port)[0] == 401
    assert services_health(port, token) == (503, '{"status":"degraded","affected":2}')


def test_a_bad_configuration_is_refused_before_any_backend_is_asked(ground, tmp_path):
    ground.up("training")
    seen = FaultyBackend(ground.ports["training"])
    config = config_text(seen.port).replace('resource_schemes = ["notes"]\n', "")
    proc, _ = run_gateway(tmp_path, config, new_key(), *DEV_ARGS)
    try:
        assert proc.popen.wait(timeout=30) == 2
        assert "'resource_schemes' is required" in proc.output() and seen.seen == []
    finally:
        proc.stop()
        seen.stop()


# --- What a failed call says ---


def rpc_error(code: int) -> Fault:
    body = {"jsonrpc": "2.0", "id": "ID", "error": {"code": code, "message": "ZEBRAMARKER not found"}}
    return Fault(body=json.dumps(body).replace('"ID"', "REQUEST_ID").encode(),
                 headers={"Content-Type": "application/json"})


@pytest.mark.parametrize("code, notice", [(types.INVALID_PARAMS, False), (types.INTERNAL_ERROR, True)])
@pytest.mark.parametrize("legacy", [False, True])
async def test_only_a_refusal_by_the_backend_itself_goes_without_the_notice(ground, code, notice, legacy):
    ground.up("training")
    faulty = FaultyBackend(ground.ports["training"], legacy=legacy)
    detail = "Backend: training" + (f"\n\n{NOTICE}" if notice else "")
    try:
        proc, url, _ = ground.gateway(config_text(faulty.port), times=NO_CHECKS)
        for method in ("tools/call", "resources/read", "prompts/get"):
            faulty.faults[method] = rpc_error(code)
        for name, first in (("training_session_summary", "Backend error (request "),
                            ("training_exercise_progression", f"{UNKNOWN_OUTCOME} (request ")):
            failed, texts = await call(url, name)
            assert failed and texts[0].startswith(first) and texts[1:] == [detail]
        async with Client(url, mode="auto") as client:
            for ask in (lambda: client.read_resource(RESOURCE), lambda: client.get_prompt("training_weekly_review",
                                                                                          {"focus": "x"})):
                with pytest.raises(MCPError) as caught:
                    await ask()
                message, _, rest = caught.value.error.message.partition("\n\n")
                assert message.startswith("Backend error (request ") and rest == detail
        assert "ZEBRAMARKER" not in proc.output()
    finally:
        faulty.stop()


async def test_a_note_that_does_not_exist_goes_without_the_notice(ground):
    """The real backend answers, so it is up; the text does not claim that the note is missing."""
    ground.up("training")
    _, url, _ = ground.gateway(config_text(ground.ports["training"]), times=NO_CHECKS)
    async with Client(url, mode="auto") as client:
        with pytest.raises(MCPError) as caught:
            await client.read_resource("notes://methodology/no-such-note.md")
    assert re.fullmatch(r"Backend error \(request [0-9a-f]{32}\)\n\nBackend: training", caught.value.error.message)
