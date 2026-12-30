"""States of the backends, the catalog that follows and the loops that check them (ADR 011).

No process here: a scripted client stands in for each backend, or a real client
points at a loopback listener. tests/test_partial_start.py has the real processes.
"""

from __future__ import annotations

import dataclasses
import io
import json
import logging
import re
import time
import tomllib

import anyio
import mcp_types as types
import pytest
from mcp import Client
from mcp.shared.exceptions import MCPError

from conftest import NOTICE, OTHER, ROOT, config_text
from faulty_backend import Fault, FaultyBackend
from mcp_gateway import backend as backend_module
from mcp_gateway import safe_logging, services as services_module
from mcp_gateway.auth import app as auth_app
from mcp_gateway.backend import BackendClient, BackendFailure, BackendRedirect, BackendSnapshot, BackendTimeout
from mcp_gateway.catalog import State
from mcp_gateway.config import ConfigError, GatewayConfig, load_config, parse_config
from mcp_gateway.policy import TRUNCATION_MARKER, ClientView, notices_length
from mcp_gateway.server import build_server
from mcp_gateway.services import Services, explain
from test_tool_errors import silent_port  # noqa: F401 - a fixture
from test_units import tool

pytestmark = pytest.mark.anyio

MARKER = "ZEBRAMARKER"
OTHER_NOTICE = "The other fictional backend is unavailable."


def failure(status: int | None = None, kind: type = BackendFailure, *, by_gateway: bool = False) -> Exception:
    error = kind(MARKER)
    error.status, error.by_gateway, error.cause = status, by_gateway, "library.SomeError"
    return error


def offer(description: str = "First.", **changes) -> BackendSnapshot:
    names = ("session_summary", "exercise_progression", "training_constraints", "cycle_state", "weekly_cardio")
    values = dict(instructions=f"{MARKER} section.", tools=[tool(name, description) for name in names],
                  prompts=[types.Prompt(name="weekly_review")], version="2026-07-28",
                  resources=[types.Resource(name="a", uri="notes://a")])
    return BackendSnapshot(**{**values, **changes})


OFFERS = {
    "ok": offer(),
    "lost": failure(),
    "timeout": failure(kind=BackendTimeout),
    "key": failure(401),
    "scope": failure(403),
    "redirect": failure(307, BackendRedirect),
    "gateway": failure(by_gateway=True),
    "gateway_401": failure(401, by_gateway=True),
    "no_tool": offer(tools=[tool("session_summary")]),
    "no_prompt": offer(prompts=[]),
    "no_scheme": offer(resources=[types.Resource(name="a", uri="a")]),
    "argument": offer(tools=[*offer().tools[:2], *offer().tools[3:], types.Tool(
        name="training_constraints", input_schema={"type": "object", "required": ["week"]})]),
    **{str(status): failure(status) for status in (400, 404, 421, 429, 500, 503)},
}


class Scripted:
    """A backend client that gives the next step of a script, and the last one for ever."""

    def __init__(self, *steps):
        self.steps, self.discoveries, self.calls = list(steps), 0, []

    async def discover(self, request_id: str) -> BackendSnapshot:
        self.discoveries += 1
        step = self.steps.pop(0) if len(self.steps) > 1 else self.steps[0]
        if callable(step):
            step = await step()
        if isinstance(step, Exception):
            raise step
        return step

    async def call_tool(self, name, arguments, **kwargs):
        self.calls.append((name, kwargs.get("version")))
        return types.CallToolResult(content=[types.TextContent(type="text", text="done")])


def settings(*, writes: bool = False, **client) -> GatewayConfig:
    """Training and, after it, the other backend. With `writes`, cycle_state needs the write scope."""
    data = tomllib.loads(config_text(1).replace("[clients.local-dev]", OTHER.replace("PORT", "1") +
                                                "[clients.local-dev]"))
    if writes:
        data["backends"]["training"]["tool_scopes"] = {"cycle_state": ["training:write"]}
    data["clients"]["local-dev"].update(client)
    return parse_config(data)


def one_backend(*steps) -> tuple[Services, Scripted]:
    client = Scripted(*steps)
    return Services(parse_config(tomllib.loads(config_text(1))), {"training": client}), client


async def check(services: Services, name: str = "training") -> None:
    services._apply(name, *await services._check(name))


def view(services: Services, client=None) -> ClientView:
    return ClientView(client=client or services.config.clients["local-dev"], config=services.config,
                      catalog=services.catalog)


@pytest.fixture
def log():
    stream = io.StringIO()
    handler = safe_logging._StderrHandler(stream)
    handler.setFormatter(safe_logging.ContentFreeFormatter())
    root = logging.getLogger()
    root.addHandler(handler)
    yield stream
    root.removeHandler(handler)


# --- transitions ---

UNSEEN, ACTIVE, DOWN, ISOLATED = State.UNSEEN, State.ACTIVE, State.DOWN, State.ISOLATED


@pytest.mark.parametrize("script, state", [
    # Never answered: one check decides.
    ("lost", UNSEEN), ("lost lost lost", UNSEEN), ("lost ok", ACTIVE), ("timeout", UNSEEN), ("gateway", UNSEEN),
    ("gateway_401", UNSEEN), ("503", UNSEEN), ("404", UNSEEN),
    ("key", ISOLATED), ("scope", ISOLATED), ("redirect", ISOLATED), ("no_tool", ISOLATED), ("no_prompt", ISOLATED),
    ("no_scheme", ISOLATED), ("argument", ISOLATED), ("lost key", ISOLATED),
    # Active: the second failure in a row counts, and isolation needs two of configuration.
    ("ok lost", ACTIVE), ("ok key", ACTIVE), ("ok lost ok lost", ACTIVE), ("ok key ok key", ACTIVE),
    ("ok lost lost", DOWN), ("ok key lost", DOWN), ("ok lost key", DOWN), ("ok timeout gateway", DOWN),
    ("ok key key", ISOLATED), ("ok no_tool no_tool", ISOLATED), ("ok redirect scope", ISOLATED),
    # Down, with the old list: two of configuration in a row.
    ("ok lost lost key", DOWN), ("ok lost lost key key", ISOLATED), ("ok lost key key", ISOLATED),
    ("ok lost lost key lost key", DOWN), ("ok lost lost ok", ACTIVE),
    # Isolated: only a complete and valid check ends it.
    ("key lost lost lost", ISOLATED), ("ok key key lost lost", ISOLATED), ("ok key key no_tool", ISOLATED),
    ("ok key key lost ok", ACTIVE),
    # A status nobody planned for means down.
    *((f"ok {status} {status}", DOWN) for status in (400, 404, 421, 429, 500)),
])
async def test_transitions(script, state):
    steps = script.split()
    services, client = one_backend(*(OFFERS[step] for step in steps))
    await services.start()
    for _ in steps[1:]:
        await check(services)
    catalog = services.catalog
    assert client.discoveries == len(steps) and catalog.states["training"] is state
    listed = {tool.name for tool in view(services).tools()}
    if state in (ACTIVE, DOWN):
        assert len(listed) == 4 and catalog.resources["training"] and catalog.takes_calls("training")
    else:  # the old list does not come back
        assert listed == {"training_constraints"} and not catalog.resources and not catalog.takes_calls("training")
    text = view(services).instructions()
    assert (NOTICE in text, MARKER in text) == ((False, True) if state is ACTIVE else (True, False))


async def test_calls_that_fail_do_not_change_the_state():
    """Only checks count: one bad call must not take a working backend down for every client."""
    services, client = one_backend(offer())
    await services.start()
    before = services.catalog

    async def failing(*args, **kwargs):
        client.calls.append(args)
        raise failure(401)

    client.call_tool = failing
    server = build_server(lambda ctx: view(services), services.backends, "Fictional.")
    async with Client(server, mode="auto") as caller:
        for _ in range(3):
            assert (await caller.call_tool("training_session_summary", {})).is_error
    assert len(client.calls) == 3 and services.catalog is before
    assert (await services.health(None)).status_code == 200


async def test_the_log_has_one_line_for_each_change_and_not_for_each_check(log):
    services, _ = one_backend(*(OFFERS[step] for step in "ok lost lost lost lost 503 503 key key key ok ok".split()))
    await services.start()
    for _ in range(11):
        await check(services)
    lines = [re.sub(r"^\S+ WARNING mcp_gateway | request=\S+", "", line) for line in log.getvalue().splitlines()]
    assert lines == [
        "backend is down: the check failed with library.SomeError backend=training",
        "backend is down: the check failed with library.SomeError backend=training status=503",  # another reason
        "backend is down: it refused the gateway's key or scopes backend=training status=401",
        "backend is isolated: it refused the gateway's key or scopes backend=training status=401",
        "backend is active backend=training",
    ]


@pytest.mark.parametrize("failure, misfit, first", [
    (BackendFailure, False, "the error is in the gateway: "),
    (BackendTimeout, False, "the error is in the gateway: "),
    (BackendRedirect, True, "its configured URL answers with a redirect. Configure the URL that answers directly. "
                            "Also, the error is in the gateway: "),
])
def test_the_reason_names_a_gateway_error_and_its_place(failure, misfit, first):
    error = failure("ZEBRAMARKER")
    error.by_gateway, error.cause = True, "TypeError at mcp_gateway.assertion.sign:1"
    assert explain(error) == (first + error.cause, misfit)


async def test_the_first_check_with_lists_that_do_not_fit_is_logged(log):
    """The backend answers every request, so no failed call tells it; the state changes only at the second one."""
    reason = "backend 'training' does not offer configured tools "
    services, _ = one_backend(*(OFFERS[step] for step in "ok no_tool no_tool no_tool no_tool ok no_tool".split()))
    await services.start()
    assert log.getvalue() == ""
    await check(services)
    [line] = log.getvalue().splitlines()
    assert services.catalog.states["training"] is ACTIVE and f"backend check failed: {reason}" in line
    assert "backend=training request=" in line and MARKER not in line
    await check(services)
    assert services.catalog.states["training"] is ISOLATED
    assert f"backend is isolated: {reason}" in log.getvalue().splitlines()[1]
    for _ in range(2):
        await check(services)
    assert len(log.getvalue().splitlines()) == 2  # the same reason again: nothing
    await check(services)
    await check(services)
    assert [" ".join(line.split()[3:6]) for line in log.getvalue().splitlines()[2:]] == [
        "backend is active", "backend check failed:"]


async def test_a_misfit_at_start_is_logged_once(log):
    services, _ = one_backend(OFFERS["no_tool"])
    await services.start()
    await check(services)
    assert len(log.getvalue().splitlines()) == 1 and "backend is isolated: " in log.getvalue()


async def test_quiet_reaches_only_its_own_task(log):
    """A real call that fails while a check is quiet keeps its line."""
    inside, done = anyio.Event(), anyio.Event()

    async def quiet_check() -> None:
        with safe_logging.quiet():
            inside.set()
            await done.wait()
            safe_logging.backend_failed("training", "check", RuntimeError(MARKER))
            logging.getLogger("mcp.client").error("line of the SDK")

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(quiet_check)
        await inside.wait()
        safe_logging.backend_failed("training", "call", RuntimeError(MARKER))
        done.set()
    [line] = log.getvalue().splitlines()
    assert "request=call" in line


# --- what each client sees ---

STATES = {"active": "ok", "never seen": "lost", "down": "ok lost lost", "isolated": "key", "back": "ok lost lost ok"}


async def in_state(name: str, config: GatewayConfig) -> tuple[Services, Scripted]:
    steps = STATES[name].split()
    client = Scripted(*(OFFERS[step] for step in steps))
    services = Services(config, {"training": client, "other": Scripted(BackendSnapshot(
        instructions="Other section.", tools=[tool("search")]))})
    await services.start()
    for _ in steps[1:]:
        await check(services)
    return services, client


@pytest.mark.parametrize("state", STATES)
async def test_permissions_do_not_depend_on_the_state(state):
    config = settings(writes=True, tools=["training_session_summary", "training_constraints", "training_cycle_state"])
    services, client = await in_state(state, config)
    server = build_server(lambda ctx: view(services), services.backends, "Fictional.")
    async with Client(server, mode="auto") as caller:
        answers = {}
        # Not on the allowlist; a write tool without the write scope; another backend; nothing at all.
        for name in ("training_weekly_cardio", "training_cycle_state", "other_search", "no_such_tool"):
            with pytest.raises(MCPError) as caught:
                await caller.call_tool(name, {})
            answers[name] = caught.value.error.model_dump_json().replace(name, "<name>")
        assert set(answers.values()) == {json.dumps({"code": -32602, "message": "Unknown tool: <name>", "data": None},
                                                    separators=(",", ":"))}
        assert client.calls == []
        result = await caller.call_tool("training_session_summary", {})
        reached = state not in ("never seen", "isolated")
        assert (result.is_error or False) is not reached and bool(client.calls) is reached


@pytest.mark.parametrize("state", STATES)
async def test_a_client_without_access_sees_no_notice_and_no_name(state):
    services, _ = await in_state(state, settings(scopes=["other:read"], tools=["other_search"], prompts=[]))
    v = view(services)
    shown = v.instructions() + "".join(tool.model_dump_json() for tool in v.tools())
    assert "Other section." in shown
    for hidden in ("training", "Fictional", MARKER):
        assert hidden not in shown


async def test_notices_follow_the_order_of_the_configuration_and_come_before_the_sections():
    both = dict(scopes=["training:read", "other:read"], tools=["training_constraints", "other_search"])
    for order in (("training", "other"), ("other", "training")):
        config = settings(**both)
        config = dataclasses.replace(config, backends={name: config.backends[name] for name in order})
        notices = {"training": NOTICE, "other": OTHER_NOTICE}
        # Checked in the opposite order: only the configuration counts.
        services = Services(config, {name: Scripted(OFFERS["lost"]) for name in reversed(order)})
        await services.start()
        text = view(services).instructions()
        assert -1 < text.index(notices[order[0]]) < text.index(notices[order[1]])
    config = settings(**both)
    services = Services(config, {"training": Scripted(offer()), "other": Scripted(OFFERS["lost"])})
    await services.start()
    text = view(services).instructions()
    assert text.index(OTHER_NOTICE) < text.index(MARKER)  # the notice of the last backend, before any section


async def test_the_limit_never_cuts_a_notice():
    """Three long notices, and a section that does not fit."""
    data = tomllib.loads(config_text(1).replace("[clients.local-dev]", OTHER.replace("PORT", "1") +
                                                "[clients.local-dev]"))
    data["backends"]["third"] = dict(data["backends"]["other"], prefix="third", key_env="K3", scopes=["third:read"],
                                     tool_scope="third:read", resource_schemes=[])
    notices = {name: f"Notice of {name}. ".ljust(1100, "x") for name in data["backends"]}
    for name, text in notices.items():
        data["backends"][name]["unavailable"] = dict(data["backends"][name]["unavailable"], notice=text)
    data["clients"]["local-dev"].update(scopes=["training:read", "other:read", "third:read"],
                                        tools=["training_constraints", "other_search", "third_search"])
    config = parse_config(data)
    data["gateway"]["instructions_limit"] = notices_length(config)  # the smallest one that is accepted
    config = parse_config(data)
    lost = {name: Scripted(OFFERS["lost"]) for name in config.backends}
    services = Services(config, lost)
    await services.start()
    assert all(text in view(services).instructions() for text in notices.values())
    assert TRUNCATION_MARKER not in view(services).instructions()
    services = Services(config, {**lost, "training": Scripted(offer(instructions="word " * 5000))})
    await services.start()
    text = view(services).instructions()
    assert len(text) <= config.instructions_limit and text.endswith(TRUNCATION_MARKER)
    assert notices["other"] in text and notices["third"] in text
    data["gateway"]["instructions_limit"] -= 1
    with pytest.raises(ConfigError, match="do not fit in 'instructions_limit'"):
        parse_config(data)


async def test_a_token_with_fewer_scopes_than_its_profile_gets_the_notice(monkeypatch):
    """The token may only write, so it does not see the notice tool; the instructions still carry the notice."""
    config = settings(writes=True, scopes=["training:read", "training:write"])
    services, _ = await in_state("down", config)
    token = type("Token", (), {"client_id": "a", "scopes": ["training:write"]})
    row = type("Row", (), {"profile": "local-dev", "max_scopes": ["training:read", "training:write"]})
    provider = type("Provider", (), {"client_row": lambda self, client_id: row})()
    monkeypatch.setattr(auth_app, "get_access_token", lambda: token)
    views = auth_app.TokenViews(provider, config, lambda: services.catalog)
    assert not views().can_see_backend("training")
    assert [tool.name for tool in views().tools()] == ["training_cycle_state"]
    assert NOTICE in views.instructions()
    services, _ = await in_state("back", config)  # the same views read the new catalog
    assert NOTICE not in views.instructions()
    token.scopes = []
    services, _ = await in_state("down", config)
    assert NOTICE not in views.instructions() and "training" not in views.instructions()


async def test_an_active_backend_that_changes_gets_a_new_list_with_the_same_permissions():
    second = offer("Second.", instructions="New section.", tools=[*offer("Second.").tools, tool("brand_new")])
    services, _ = one_backend(offer(), second)
    await services.start()
    before, old = view(services), services.catalog
    await check(services)
    after = view(services)
    assert {tool.description for tool in before.tools()} == {"First."}  # a request keeps what it began with
    assert {tool.description for tool in after.tools()} == {"Second."} and "New section." in after.instructions()
    assert [tool.name for tool in after.tools()] == [tool.name for tool in before.tools()]
    assert after.tool("training_brand_new") is None and services.catalog is not old
    with pytest.raises(dataclasses.FrozenInstanceError):
        old.states = {}


async def test_a_call_uses_the_protocol_version_of_its_catalog():
    services, client = one_backend(offer(version="2025-11-25"), offer())
    await services.start()
    kept = view(services)
    await check(services)
    for current, version in ((kept, "2025-11-25"), (view(services), "2026-07-28")):
        server = build_server(lambda ctx, current=current: current, services.backends, "Fictional.")
        async with Client(server, mode="auto") as caller:
            await caller.call_tool("training_session_summary", {})
        assert client.calls[-1] == ("session_summary", version)


async def test_an_incomplete_discovery_does_not_change_the_version(tmp_path):
    """A backend that is starting can refuse the modern request and look like an older one."""
    from conftest import new_key, start_backend

    key = new_key()
    real, real_port = start_backend(tmp_path, key)
    faulty = FaultyBackend(real_port)
    config = parse_config(tomllib.loads(config_text(faulty.port)))
    client = BackendClient(config.backends["training"], backend_module.assertion.decode_key(key))
    try:
        assert (await client.discover("1")).version == client.negotiated_version == "2026-07-28"
        faulty.faults["server/discover"] = Fault(404)
        faulty.faults["tools/list"] = Fault(503)
        with pytest.raises(BackendFailure):
            await client.discover("2")
        assert client.negotiated_version == "2026-07-28"
    finally:
        faulty.stop()
        real.stop()


# --- the loops ---


@pytest.fixture
def quick(monkeypatch):
    monkeypatch.setattr(services_module, "ACTIVE_SECONDS", 0.05)
    monkeypatch.setattr(services_module, "RETRY_SECONDS", 0.02)


async def until(ready) -> None:
    with anyio.fail_after(5):
        while not ready():
            await anyio.sleep(0.01)


async def state(services: Services) -> tuple[int, dict]:
    answer = await services.health(None)
    return answer.status_code, json.loads(answer.body)


async def test_an_error_inside_a_loop_is_logged_once_and_the_loop_goes_on(monkeypatch, quick, log):
    services, client = one_backend(offer(), offer("Second."))
    await services.start()
    old, real = services.catalog, services_module.build_catalog

    def broken(*args):
        raise RuntimeError(MARKER)

    monkeypatch.setattr(services_module, "build_catalog", broken)
    monkeypatch.setattr(services_module, "STALE_SECONDS", 0.5)
    async with services.lifespan(None):
        await until(lambda: client.discoveries > 5)
        assert services.catalog is old
        assert log.getvalue().count("unexpected gateway error error=RuntimeError") == 1 and MARKER not in log.getvalue()
        await anyio.sleep(0.6)
        assert await state(services) == (503, {"status": "degraded", "affected": 1})
        monkeypatch.setattr(services_module, "build_catalog", real)
        await until(lambda: services.catalog is not old)
        assert await state(services) == (200, {"status": "ok", "affected": 0})


def raising(*args, **kwargs):
    raise RuntimeError(MARKER)


async def test_the_loop_goes_on_when_neither_the_catalog_nor_the_log_line_can_be_written(monkeypatch, quick):
    services, client = one_backend(offer(), offer("Second."))
    await services.start()
    old, real = services.catalog, services_module.build_catalog
    monkeypatch.setattr(services_module, "build_catalog", raising)
    monkeypatch.setattr(safe_logging, "unexpected_error", raising)
    server = build_server(lambda ctx: view(services), services.backends, "Fictional.")
    async with services.lifespan(None):  # an error that left the loop would end this block, and /mcp with it
        await until(lambda: client.discoveries > 5)
        assert services.catalog is old
        async with Client(server, mode="auto") as caller:
            assert (await caller.call_tool("training_session_summary", {})).content[0].text == "done"
        monkeypatch.setattr(services_module, "build_catalog", real)
        await until(lambda: services.catalog is not old)
        assert await state(services) == (200, {"status": "ok", "affected": 0})


async def test_a_backend_comes_back_while_its_state_line_can_never_be_written(monkeypatch, quick):
    services, client = one_backend(offer(), failure())
    await services.start()
    monkeypatch.setattr(safe_logging, "backend_state", raising)
    async with services.lifespan(None):
        await until(lambda: services.catalog.states["training"] is DOWN)
        assert await state(services) == (503, {"status": "degraded", "affected": 1})
        client.steps = [offer()]
        await until(lambda: services.catalog.states["training"] is ACTIVE)
        count = client.discoveries
        await until(lambda: client.discoveries > count + 2)  # and it stays so
        assert await state(services) == (200, {"status": "ok", "affected": 0})
        assert NOTICE not in view(services).instructions()


# An error in the code that handles errors, or in the check itself: (where, name, what the backend does then).
BROKEN = {
    "explain": (services_module, "explain", "lost"),
    "types": (safe_logging, "error_types", "raise"),
    "place": (safe_logging, "place", "raise"),
    "lists": (services_module, "check_snapshot", "ok"),
    "check": (None, "", "raise"),
    "backend_line": (safe_logging, "check_failed", "no_tool"),
    "state_line": (safe_logging, "backend_state", "lost"),
    "unexpected_line": (safe_logging, "unexpected_error", "raise"),
}


@pytest.mark.parametrize("case", BROKEN)
async def test_an_error_while_an_error_is_handled_still_brings_the_notice(monkeypatch, quick, log, case):
    module, name, then = BROKEN[case]
    services, client = one_backend(offer())
    await services.start()
    assert MARKER in view(services).instructions()
    original = getattr(module, name) if module else None
    if module:
        monkeypatch.setattr(module, name, raising)
    client.steps = [RuntimeError(MARKER) if then == "raise" else OFFERS[then]]
    async with services.lifespan(None):
        await until(lambda: NOTICE in view(services).instructions())
        assert MARKER not in view(services).instructions()  # the old section is gone
        assert (await state(services))[0] == 503
        count = client.discoveries
        await until(lambda: client.discoveries > count + 2)  # the loop goes on
        if module:
            monkeypatch.setattr(module, name, original)
        client.steps = [offer()]
        await until(lambda: NOTICE not in view(services).instructions())
        assert await state(services) == (200, {"status": "ok", "affected": 0})
    assert MARKER not in log.getvalue()


@pytest.fixture
def picky(monkeypatch):
    """No catalog can be built with a list that has the description "Bad."."""
    real = services_module.build_catalog

    def build(config, snapshots, states):
        if any(tool.description == "Bad." for snapshot in snapshots.values() for tool in snapshot.tools):
            raise RuntimeError(MARKER)
        return real(config, snapshots, states)

    monkeypatch.setattr(services_module, "build_catalog", build)


async def test_lists_that_break_the_catalog_count_as_a_failed_check(picky, quick, log):
    services, client = one_backend(offer(), offer("Bad."))
    await services.start()
    async with services.lifespan(None):
        await until(lambda: services.catalog.states["training"] is DOWN)
        assert NOTICE in view(services).instructions()
        await until(lambda: client.discoveries > 6)
    assert log.getvalue().count("unexpected gateway error") == 1
    assert log.getvalue().count("backend is down: the error is in the gateway: RuntimeError at ") == 1


async def test_lists_that_break_the_catalog_bring_the_notice_at_the_second_check_and_a_good_answer_ends_it(picky):
    services, _ = one_backend(offer(), offer("Bad."), offer("Bad."), offer("Third."))
    await services.start()

    def seen() -> tuple:
        return services.catalog.states["training"], view(services).instructions(), view(services).tools()

    first = seen()
    assert first[0] is ACTIVE and f"{MARKER} section." in first[1] and NOTICE not in first[1]
    await check(services)
    assert seen() == first and await state(services) == (200, {"status": "ok", "affected": 0})
    await check(services)
    now, text, tools = seen()
    assert now is DOWN and NOTICE in text and MARKER not in text
    assert [tool.name for tool in tools] == [tool.name for tool in first[2]]  # the old list stays
    assert await state(services) == (503, {"status": "degraded", "affected": 1})
    await check(services)
    now, text, tools = seen()
    assert now is ACTIVE and text == first[1] and {tool.description for tool in tools} == {"Third."}
    assert [tool.name for tool in tools] == [tool.name for tool in first[2]]
    assert await state(services) == (200, {"status": "ok", "affected": 0})


@pytest.mark.parametrize("script, expected", [("lost", UNSEEN), ("ok lost lost", DOWN)])
async def test_a_backend_that_was_down_and_returns_with_lists_that_break_the_catalog_logs_the_new_reason(
        picky, log, script, expected):
    steps = [OFFERS[step] for step in script.split()]
    services, _ = one_backend(*steps, offer("Bad."))
    await services.start()
    for _ in steps[1:]:
        await check(services)
    before = log.getvalue().splitlines()
    assert f"backend is {expected.value}: the check failed with library.SomeError" in before[-1]
    await check(services)
    await check(services)
    [line] = log.getvalue().splitlines()[len(before):]  # one line, and the second time nothing
    assert re.search(rf"backend is {expected.value}: the error is in the gateway: "
                     r"RuntimeError at mcp_gateway\.services\._replace:\d+ backend=training", line)
    assert MARKER not in line and services.catalog.states["training"] is expected
    assert NOTICE in view(services).instructions()


@pytest.mark.parametrize("broken", ["discover", "catalog", "discover and log"])
async def test_an_unexpected_error_at_start_takes_down_only_its_own_backend(monkeypatch, broken):
    real = services_module.build_catalog

    def picky(config, snapshots, states):
        if "training" in snapshots:
            raise RuntimeError(MARKER)
        return real(config, snapshots, states)

    if broken == "catalog":
        monkeypatch.setattr(services_module, "build_catalog", picky)
    if broken == "discover and log":
        for name in ("unexpected_error", "backend_state", "error_types"):
            monkeypatch.setattr(safe_logging, name, raising)
    other = BackendSnapshot(instructions="Other section.", tools=[tool("search")])
    config = settings(scopes=["training:read", "other:read"], tools=["training_constraints", "other_search"])
    training, working = Scripted(offer() if broken == "catalog" else RuntimeError(MARKER)), Scripted(other)
    services = Services(config, {"training": training, "other": working})
    await services.start()
    assert services.catalog.states == {"training": UNSEEN, "other": ACTIVE}
    text = view(services).instructions()
    assert NOTICE in text and "Other section." in text and MARKER not in text
    assert OTHER_NOTICE not in text and await state(services) == (503, {"status": "degraded", "affected": 1})
    server = build_server(lambda ctx: view(services), services.backends, "Fictional.")
    async with Client(server, mode="auto") as caller:
        result = await caller.call_tool("other_search", {})
        assert not result.is_error and result.content[0].text == "done"
        result = await caller.call_tool("training_constraints", {})
        assert result.is_error and result.content[1].text == f"Backend: training\n\n{NOTICE}"
    assert [name for name, _ in working.calls] == ["search"] and training.calls == []


async def test_a_check_does_not_hold_an_error_that_ends_the_process():
    class Over(BaseException):
        pass

    async def over() -> BackendSnapshot:
        raise Over

    services, _ = one_backend(offer(), over)
    await services.start()
    with pytest.raises(Over):
        await services._check("training")


@pytest.mark.parametrize("name", ["raised_by_gateway", "error_types", "only_code", "backend_failed",
                                  "unexpected_error"])
async def test_a_call_answers_when_its_error_cannot_be_classified_or_logged(monkeypatch, name):
    """The real client: the class of the failure and the answer stay the same."""
    faulty = FaultyBackend(1)
    faulty.faults["tools/call"] = Fault(503)
    config = parse_config(tomllib.loads(config_text(faulty.port)))
    client = BackendClient(config.backends["training"], b"\0" * 32)
    services = Services(config, {"training": Scripted(offer())})
    await services.start()
    monkeypatch.setattr(safe_logging, name, raising)
    if name == "unexpected_error":  # it is used only for an error of the gateway
        monkeypatch.setattr(safe_logging, "raised_by_gateway", lambda error: True)
    try:
        with pytest.raises(BackendFailure) as caught:
            await client.call_tool("cycle_state", {}, subject="a", scopes=[], request_id="1", version="2026-07-28")
        assert caught.value.status == 503 and MARKER not in caught.value.cause
        server = build_server(lambda ctx: view(services), {"training": client}, "Fictional.")
        async with Client(server, mode="auto") as caller:
            result = await caller.call_tool("training_cycle_state", {})
    finally:
        faulty.stop()
    assert result.is_error and result.content[0].text.startswith("Não sei se a ação foi concluída.")
    assert result.content[1].text == f"Backend: training\n\n{NOTICE}"


async def test_a_call_answers_when_an_unforeseen_error_cannot_be_logged(monkeypatch):
    """The server writes this line itself, because the backend client did not see the error."""
    services, client = one_backend(offer())
    await services.start()
    monkeypatch.setattr(client, "call_tool", raising)
    monkeypatch.setattr(safe_logging, "unexpected_error", raising)
    server = build_server(lambda ctx: view(services), services.backends, "Fictional.")
    async with Client(server, mode="auto") as caller:
        result = await caller.call_tool("training_cycle_state", {})
    assert result.is_error and result.content[0].text.startswith("Não sei se a ação foi concluída.")
    assert result.content[1].text == f"Backend: training\n\n{NOTICE}"


async def test_a_stuck_loop_changes_the_health_answer(monkeypatch, quick):
    services, client = one_backend(offer(), anyio.sleep_forever)
    monkeypatch.setattr(services_module, "STALE_SECONDS", 0.3)
    await services.start()
    async with services.lifespan(None):
        assert (await state(services))[0] == 200
        await until(lambda: client.discoveries == 2)
        await anyio.sleep(0.4)
        assert await state(services) == (503, {"status": "degraded", "affected": 1})


async def test_a_loop_waits_first_and_asks_again_sooner_after_a_failure(monkeypatch):
    waits: list[float] = []

    class Over(BaseException):
        pass

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        if len(waits) == 5:
            raise Over  # not an Exception, so the loop does not hold it

    services, client = one_backend(*(OFFERS[step] for step in "ok lost lost ok".split()))
    await services.start()
    monkeypatch.setattr(services_module.anyio, "sleep", sleep)
    with pytest.raises(Over):
        await services._watch("training")
    assert waits == [60.0, 15.0, 15.0, 60.0, 60.0]
    assert client.discoveries == 5  # one at start, and one after each finished wait


async def test_the_loops_end_with_the_application(quick):
    services, client = one_backend(offer(), anyio.sleep_forever)
    await services.start()
    started = time.monotonic()
    async with services.lifespan(None):
        await until(lambda: client.discoveries == 2)
    assert time.monotonic() - started < 2


async def test_the_start_asks_every_backend_at_the_same_time():
    together = 0

    async def slow() -> BackendSnapshot:
        nonlocal together
        together += 1
        await until(lambda: together == 2)  # it hangs when they are asked one after the other
        return offer()

    config = settings()
    services = Services(config, {"training": Scripted(slow), "other": Scripted(slow)})
    await services.start()
    assert services.catalog.states["training"] is ACTIVE


async def test_a_whole_discovery_has_a_shorter_limit_than_a_call(monkeypatch, silent_port):  # noqa: F811
    assert backend_module.DISCOVERY_SECONDS == 10.0
    monkeypatch.setattr(backend_module, "DISCOVERY_SECONDS", 0.4)
    config = parse_config(tomllib.loads(config_text(silent_port))).backends["training"]
    for limit, shortest, longest in ((20.0, 0.3, 3.0), (0.1, 0.05, 0.35)):  # the smaller of the two
        client = BackendClient(dataclasses.replace(config, timeout_seconds=limit), b"\0" * 32)
        started = time.monotonic()
        with pytest.raises(BackendTimeout):
            await client.discover("1")
        assert shortest <= time.monotonic() - started < longest
    client = BackendClient(dataclasses.replace(config, timeout_seconds=1.0), b"\0" * 32)
    started = time.monotonic()
    with pytest.raises(BackendTimeout):
        await client.call_tool("cycle_state", {}, subject="a", scopes=[], request_id="1")
    assert time.monotonic() - started >= 0.9


async def test_the_code_of_an_error_is_read_inside_a_group_and_only_when_it_is_the_only_one():
    def error(code: int) -> MCPError:
        return MCPError(code=code, message=MARKER)

    refused = error(types.INVALID_PARAMS)
    assert safe_logging.only_code(refused, MCPError) == types.INVALID_PARAMS
    assert safe_logging.only_code(ExceptionGroup("a", [ExceptionGroup("b", [refused])]), MCPError) == types.INVALID_PARAMS
    for other in (error(types.INTERNAL_ERROR), RuntimeError(MARKER)):
        assert safe_logging.only_code(ExceptionGroup("a", [refused, other]), MCPError) is None


# --- the configuration (ADR 011) ---


def changed(change) -> dict:
    data = tomllib.loads(config_text(1).replace("[clients.local-dev]", OTHER.replace("PORT", "1") +
                                                "[clients.local-dev]"))
    change(data["backends"]["training"], data)
    return data


@pytest.mark.parametrize("change, message", [
    (lambda t, d: t.pop("resource_schemes"), "'resource_schemes' is required"),
    (lambda t, d: t.update(resource_schemes=["notes://"]), "without '://'"),
    (lambda t, d: t.update(resource_schemes=["notes", "NOTES"]), "duplicates"),
    (lambda t, d: t.update(resource_schemes=["notes", "Other"]), "'other' is declared by two backends"),
    (lambda t, d: t.pop("unavailable"), r"\[backends.training.unavailable\] is required"),
    (lambda t, d: t["unavailable"].pop("notice"), "'notice'"),
    (lambda t, d: t["unavailable"].update(notice="  "), "'notice'"),
    (lambda t, d: t["unavailable"].pop("tool"), "'tool'"),
    (lambda t, d: t["unavailable"].update(tool="no_such_tool"), "not in 'tools'"),
    (lambda t, d: t.update(tool_scopes={"training_constraints": ["training:write"]}), "must be a read tool"),
    (lambda t, d: t["unavailable"].update(notice="x" * 8000), "do not fit in 'instructions_limit'"),
    (lambda t, d: d["clients"]["local-dev"].update(tools=["training_session_summary"]),
     "also needs 'training_constraints'"),
    (lambda t, d: d["clients"]["local-dev"].update(tools=[], prompts=[]), "also needs 'training_constraints'"),  # notes
])
def test_a_configuration_that_could_lose_a_notice_is_refused(change, message):
    with pytest.raises(ConfigError, match=message):
        parse_config(changed(change))


def test_a_profile_needs_no_notice_tool_of_a_backend_it_cannot_use():
    config = parse_config(changed(lambda t, d: d["clients"]["local-dev"].update(
        scopes=["other:read"], tools=["other_search"], prompts=[])))
    assert not config.clients["local-dev"].reaches(config.backends["training"])


@pytest.mark.parametrize("path", ["gateway.example.toml", "examples/gateway.local.toml"])
def test_the_notices_of_the_examples_say_what_they_must(path):
    config = load_config(ROOT / path)
    for backend in config.backends.values():
        notice, public = backend.notice, backend.tools[backend.notice_tool]
        assert "\n" not in notice and "unavailable or did not answer" in notice and "Do not assume" in notice
        assert f"Call {public} the next time" in notice and "not again in this same answer" in notice
        assert f"when {public} answers without an error" in notice and "answer still holds" in notice
        assert not re.search(r"try again|retry|repeat", notice, re.I)
    assert next(iter(config.backends)) == "training"
    if "brain" in config.backends:  # its search needs an argument, and a notice tool must not
        assert config.backends["brain"].notice_tool == "open_items"
