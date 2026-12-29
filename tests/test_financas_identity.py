"""The financas backend's assertion check on whole HTTP requests (ADR 005, ADR 009).

`test_units.py` runs the same unit tests on both copies of the verifier. Here the
requests go through the financas `AssertionMiddleware`, in process, with the keys
read by `load_keys` as at start-up, so the wiring between the two is tested too.
"""

from __future__ import annotations

import time

import httpx2
import pytest

from conftest import new_key
from financas_backend import server
from mcp_gateway import assertion

pytestmark = pytest.mark.anyio

ACCEPTED = (200, None)


class Backend:
    """The middleware in front of an app that only counts the requests that reach it."""

    def __init__(self, **environ: str):
        self.reached = 0
        self.app = server.AssertionMiddleware(self._inner, server.load_keys(environ))

    async def _inner(self, scope, receive, send) -> None:
        self.reached += 1
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    async def call(self, header: str, tool: str = "confirm_capture") -> tuple[int, str | None]:
        """The status and the refusal code of one `tools/call`."""
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool}}
        transport = httpx2.ASGITransport(app=self.app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://financas.invalid") as client:
            response = await client.post("/mcp", json=body, headers={assertion.HEADER: header})
        return response.status_code, response.json().get("error")


def signed(key: str, **overrides) -> str:
    args = dict(audience="financas", subject="test", scopes=["financas:read", "financas:write"],
                method="tools/call", name="confirm_capture")
    args.update(overrides)
    return assertion.sign(assertion.decode_key(key), **args)


async def test_an_assertion_is_accepted_once():
    key = new_key()
    backend = Backend(FINANCAS_GATEWAY_KEY=key)
    header = signed(key)
    assert await backend.call(header) == ACCEPTED
    assert await backend.call(header) == (401, "identity.replayed")
    assert await backend.call(signed(key)) == ACCEPTED  # a new assertion for the same call is not a replay
    assert backend.reached == 2


@pytest.mark.parametrize("age, expected", [
    (0, ACCEPTED),
    (75, ACCEPTED),  # 60 s of life and 30 s of clock skew
    (120, (401, "identity.expired")),
    (-120, (401, "identity.expired")),  # issued in the future
], ids=["fresh", "inside-the-skew", "expired", "future"])
async def test_an_assertion_is_valid_only_around_its_lifetime(age, expected):
    key = new_key()
    backend = Backend(FINANCAS_GATEWAY_KEY=key)
    assert await backend.call(signed(key, now=int(time.time()) - age)) == expected
    assert backend.reached == (expected == ACCEPTED)


@pytest.mark.parametrize("signed_for, called", [
    ("discard_capture", "confirm_capture"),
    ("confirm_capture", "discard_capture"),
    ("pending_review", "confirm_capture"),
])
async def test_an_assertion_for_one_tool_does_not_call_another(signed_for, called):
    key = new_key()
    backend = Backend(FINANCAS_GATEWAY_KEY=key)
    assert await backend.call(signed(key, name=signed_for), tool=called) == (401, "identity.wrong_call")
    assert backend.reached == 0


async def test_an_assertion_signed_with_another_key_is_refused():
    backend = Backend(FINANCAS_GATEWAY_KEY=new_key(), FINANCAS_GATEWAY_KEY_PREVIOUS=new_key())
    assert await backend.call(signed(new_key())) == (401, "identity.bad_signature")
    assert backend.reached == 0


async def test_the_previous_key_is_accepted_only_while_it_is_configured():
    current, previous = new_key(), new_key()
    rotating = Backend(FINANCAS_GATEWAY_KEY=current, FINANCAS_GATEWAY_KEY_PREVIOUS=previous)
    assert await rotating.call(signed(current)) == ACCEPTED
    assert await rotating.call(signed(previous)) == ACCEPTED
    for environ in ({}, {"FINANCAS_GATEWAY_KEY_PREVIOUS": ""}):
        rotated = Backend(FINANCAS_GATEWAY_KEY=current, **environ)
        assert await rotated.call(signed(current)) == ACCEPTED
        assert await rotated.call(signed(previous)) == (401, "identity.bad_signature")


async def test_a_replay_is_refused_with_the_previous_key_too():
    previous = new_key()
    backend = Backend(FINANCAS_GATEWAY_KEY=new_key(), FINANCAS_GATEWAY_KEY_PREVIOUS=previous)
    header = signed(previous)
    assert await backend.call(header) == ACCEPTED
    assert await backend.call(header) == (401, "identity.replayed")


def test_an_invalid_previous_key_stops_the_start_without_showing_it():
    with pytest.raises(SystemExit) as caught:
        server.load_keys({"FINANCAS_GATEWAY_KEY": new_key(), "FINANCAS_GATEWAY_KEY_PREVIOUS": "short-value"})
    assert "FINANCAS_GATEWAY_KEY_PREVIOUS must hold" in str(caught.value)
    assert "short-value" not in str(caught.value)
