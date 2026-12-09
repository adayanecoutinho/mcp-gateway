"""Unit tests: names, configuration, assertion, catalog, policy and start-up refusals."""

from __future__ import annotations

import argparse
import base64
import json
import tomllib

import mcp_types as types
import pytest

from conftest import ROOT, config_text, new_key
from identity import IdentityError, ReplayCache, verify
from mcp_gateway import assertion
from mcp_gateway.backend import AssertionAuth, BackendSnapshot
from mcp_gateway.catalog import CatalogError, build_catalog
from mcp_gateway.cli import StartupRefused, check_mode, is_loopback, prepare
from mcp_gateway.config import ConfigError, load_backend_keys, load_config, parse_config
from mcp_gateway.naming import default_public_name, rewrite_names, surviving_names, validate_public_name
from mcp_gateway.policy import TRUNCATION_MARKER, ClientView


# --- names (ADR 004) ---------------------------------------------------------

def test_default_public_name_does_not_repeat_prefix():
    assert default_public_name("training", "session_summary") == "training_session_summary"
    assert default_public_name("training", "training_constraints") == "training_constraints"
    assert default_public_name("brain", "search") == "brain_search"


@pytest.mark.parametrize("bad", ["has.dot", "has space", "", "x" * 65, "ação"])
def test_public_name_rules(bad):
    with pytest.raises(ValueError):
        validate_public_name(bad)


def test_rewrite_is_whole_word_and_single_pass():
    mapping = {"cycle_state": "training_cycle_state", "state": "training_state",
               "training_constraints": "training_constraints"}
    text = "Call training_constraints first, then cycle_state; state-of-art and my_cycle_state stay."
    out = rewrite_names(text, mapping)
    assert out == ("Call training_constraints first, then training_cycle_state; "
                   "state-of-art and my_cycle_state stay.")
    assert surviving_names(out, mapping) == set()


# --- configuration -------------------------------------------------------------

def base_config(**client) -> dict:
    data = tomllib.loads(config_text(8101))
    data["clients"]["local-dev"].update(client)
    return data


def test_example_config_is_valid():
    config = load_config(ROOT / "gateway.example.toml")
    assert config.backends["training"].tools["training_constraints"] == "training_constraints"
    assert "training_session_summary" in config.clients["local-dev"].tools


def test_collision_in_public_names_is_refused():
    data = base_config()
    data["backends"]["training"]["public_names"] = {"weekly_cardio": "training_session_summary"}
    with pytest.raises(ConfigError, match="collision"):
        parse_config(data)


def test_collision_across_backends_is_refused():
    data = base_config()
    data["backends"]["other"] = dict(data["backends"]["training"], prefix="training", key_env="K2",
                                     scopes=["other:read"], tool_scope="other:read", prompts=[],
                                     public_names={})
    with pytest.raises(ConfigError, match="collision"):
        parse_config(data)


@pytest.mark.parametrize("client, message", [
    ({"scopes": ["training:write"]}, "needs 'training:read'"),
    ({"scopes": ["unknown:read"]}, "unknown scopes"),
    ({"tools": ["training_not_configured"]}, "unknown public tools"),
])
def test_client_rules(client, message):
    with pytest.raises(ConfigError, match=message):
        parse_config(base_config(**client))


def test_keys_must_have_32_bytes():
    config = parse_config(base_config())
    with pytest.raises(ConfigError, match="at least 32 bytes"):
        load_backend_keys(config, {"GATEWAY_KEY_TRAINING": "short"})
    with pytest.raises(ConfigError):
        load_backend_keys(config, {})
    assert load_backend_keys(config, {"GATEWAY_KEY_TRAINING": "k" * 32})["training"] == b"k" * 32


# --- assertion (ADR 005) -------------------------------------------------------

def signed(key: bytes, **overrides) -> str:
    args = dict(audience="training", subject="local-dev", scopes=["training:read"], method="tools/call",
                name="session_summary")
    args.update(overrides)
    return assertion.sign(key, **args)


def check(header: str, keys: list[bytes], **overrides):
    args = dict(audience="training", method="tools/call", name="session_summary",
                required_scope="training:read", replay=ReplayCache())
    args.update(overrides)
    return verify(header, keys, **args)


def test_gateway_assertion_verifies_in_backend():
    key = new_key().encode()
    claims = check(signed(key), [key])
    assert claims["sub"] == "local-dev" and claims["iss"] == "mcp-gateway" and claims["v"] == 1
    assert claims["exp"] - claims["iat"] == 60


def test_assertion_format_is_compact_json_without_padding():
    header = signed(new_key().encode())
    payload, signature = header.split(".")
    assert "=" not in header
    raw = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
    assert raw == json.dumps(json.loads(raw), separators=(",", ":"), sort_keys=True).encode()
    assert len(base64.urlsafe_b64decode(signature + "=" * (-len(signature) % 4))) == 32


@pytest.mark.parametrize("case, code, status", [
    ("missing", "identity.missing", 401),
    ("other_key", "identity.bad_signature", 401),
    ("tampered", "identity.bad_signature", 401),
    ("audience", "identity.wrong_audience", 401),
    ("expired", "identity.expired", 401),
    ("other_tool", "identity.wrong_call", 401),
    ("other_method", "identity.wrong_call", 401),
    ("no_scope", "identity.insufficient_scope", 403),
])
def test_backend_refusals(case, code, status):
    key = new_key().encode()
    header = {
        "missing": None,
        "other_key": signed(new_key().encode()),
        "tampered": signed(key)[:-2] + "AA",
        "audience": signed(key, audience="brain"),
        "expired": signed(key, now=1_000_000),
        "other_tool": signed(key, name="weekly_cardio"),
        "other_method": signed(key, method="prompts/get"),
        "no_scope": signed(key, scopes=["training:write"]),
    }[case]
    with pytest.raises(IdentityError) as caught:
        check(header, [key])
    assert (caught.value.code, caught.value.status) == (code, status)


def test_backend_accepts_previous_key_and_refuses_replay():
    old, new = new_key().encode(), new_key().encode()
    header = signed(old)
    replay = ReplayCache()
    check(header, [new, old], replay=replay)
    with pytest.raises(IdentityError, match="identity.replayed"):
        check(header, [new, old], replay=replay)


def test_auth_signs_each_request_for_its_own_method():
    import httpx2

    key = new_key().encode()
    auth = AssertionAuth(key, audience="training", subject="local-dev", scopes=["training:read"],
                         request_id="rid")
    for method, params, name in [("server/discover", {}, None),
                                 ("tools/call", {"name": "cycle_state"}, "cycle_state"),
                                 ("resources/read", {"uri": "notes://x"}, "notes://x")]:
        request = httpx2.Request("POST", "http://backend/mcp",
                                 json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        signed_request = next(auth.auth_flow(request))
        claims = check(signed_request.headers[assertion.HEADER], [key], method=method, name=name)
        assert claims["method"] == method
        assert signed_request.headers[assertion.REQUEST_ID_HEADER] == "rid"


# --- catalog and policy (ADR 002, 004) ---------------------------------------

def tool(name: str, description: str = "") -> types.Tool:
    return types.Tool(name=name, description=description, input_schema={"type": "object"})


def snapshot(**overrides) -> BackendSnapshot:
    values = dict(
        instructions="Call training_constraints first, then cycle_state. Use session_summary.",
        tools=[tool("session_summary", "See cycle_state."), tool("exercise_progression"),
               tool("training_constraints", "Also returns cycle_state."), tool("cycle_state"),
               tool("weekly_cardio"), tool("internal_maintenance")],
        resources=[types.Resource(name="rules", uri="notes://methodology/a.md")],
        prompts=[types.Prompt(name="weekly_review", description="Uses session_summary.")],
    )
    values.update(overrides)
    return BackendSnapshot(**values)


def view(data: dict | None = None, snap: BackendSnapshot | None = None) -> ClientView:
    config = parse_config(data or base_config())
    catalog = build_catalog(config, {"training": snap or snapshot()})
    return ClientView(client=config.clients["local-dev"], config=config, catalog=catalog)


def test_no_original_name_survives_in_instructions_or_descriptions():
    v = view()
    renames = dict(v.config.backends["training"].tools) | v.config.backends["training"].prompts
    texts = [v.instructions()] + [t.description for _, t in v.catalog.tools.values()]
    texts += [p.description for _, p in v.catalog.prompts.values()]
    for text in texts:
        assert surviving_names(text, renames) == set(), text


def test_allowlist_filters_tools_and_prompts():
    v = view()
    assert {t.name for t in v.tools()} == {"training_session_summary", "training_exercise_progression",
                                           "training_constraints", "training_cycle_state"}
    assert v.tool("training_weekly_cardio") is None
    assert v.tool("training_internal_maintenance") is None
    assert v.tool("training_cycle_state").original == "cycle_state"
    assert [p.name for p in v.prompts()] == ["training_weekly_review"]


def test_client_without_backend_scope_sees_nothing_of_it():
    data = base_config()
    data["backends"]["other"] = {"url": "http://127.0.0.1:1/mcp", "prefix": "other", "key_env": "K2",
                                 "scopes": ["other:read"], "tool_scope": "other:read", "tools": ["search"]}
    data["clients"]["local-dev"]["tools"].append("other_search")
    config = parse_config(data)
    catalog = build_catalog(config, {
        "training": snapshot(),
        "other": BackendSnapshot(instructions="Other backend: call search.", tools=[tool("search")],
                                 resources=[types.Resource(name="o", uri="other://x")]),
    })
    v = ClientView(client=config.clients["local-dev"], config=config, catalog=catalog)
    assert v.tool("other_search") is None
    assert all(not str(r.uri).startswith("other://") for r in v.resources())
    assert v.resource_backend("other://x") is None
    assert "Other backend" not in v.instructions()
    assert v.scopes_for("training") == ["training:read"]


def test_resource_scheme_clash_refuses_to_start():
    data = base_config()
    data["backends"]["other"] = {"url": "http://127.0.0.1:1/mcp", "prefix": "other", "key_env": "K2",
                                 "scopes": ["other:read"], "tool_scope": "other:read", "tools": ["search"]}
    config = parse_config(data)
    clash = BackendSnapshot(tools=[tool("search")], resources=[types.Resource(name="n", uri="notes://b")])
    with pytest.raises(CatalogError, match="scheme 'notes'"):
        build_catalog(config, {"training": snapshot(), "other": clash})


def test_missing_configured_tool_refuses_to_start():
    with pytest.raises(CatalogError, match="does not offer"):
        view(snap=snapshot(tools=[tool("session_summary")]))


def test_instructions_are_truncated_at_limit():
    data = base_config()
    data["gateway"]["instructions_limit"] = 600
    text = view(data, snapshot(instructions="word " * 500)).instructions()
    assert len(text) <= 600 and text.endswith(TRUNCATION_MARKER)


# --- start-up refusals (no OAuth yet) -----------------------------------------

def args(**overrides) -> argparse.Namespace:
    values = dict(config=str(ROOT / "gateway.example.toml"), host="127.0.0.1", port=8080,
                  insecure_dev=True, dev_client="local-dev")
    values.update(overrides)
    return argparse.Namespace(**values)


@pytest.mark.parametrize("overrides, message", [
    ({"insecure_dev": False}, "OAuth is not implemented"),
    ({"dev_client": None}, "OAuth is not implemented"),
    ({"host": "0.0.0.0"}, "loopback"),
    ({"host": "203.0.113.7"}, "loopback"),
    ({"dev_client": "someone-else"}, "not in the configuration"),
])
def test_dev_mode_refusals(overrides, message):
    config = load_config(ROOT / "gateway.example.toml")
    with pytest.raises(StartupRefused, match=message):
        check_mode(args(**overrides), config)


def test_loopback_detection():
    assert is_loopback("127.0.0.1") and is_loopback("::1") and is_loopback("localhost")
    assert not is_loopback("0.0.0.0") and not is_loopback("gateway.example.invalid")


@pytest.mark.anyio
async def test_prepare_refuses_without_key(monkeypatch):
    monkeypatch.delenv("GATEWAY_KEY_TRAINING", raising=False)
    with pytest.raises(StartupRefused, match="GATEWAY_KEY_TRAINING"):
        await prepare(args())
