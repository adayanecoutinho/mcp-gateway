"""Unit tests: names, configuration, assertion, catalog, policy and start-up refusals."""

from __future__ import annotations

import argparse
import base64
import dataclasses
import json
import tomllib

import mcp_types as types
import pytest

import identity as example_identity
from conftest import ROOT, config_text, new_key
from financas_backend import identity as financas_identity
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
    training = config.backends["training"]
    assert training.tools["training_constraints"] == "training_constraints"
    assert training.tool_scope == "training:read"
    assert training.default_tool_scopes == ("training:read",)
    assert training.tool_scopes == {}
    assert training.discovery_scopes() == ["training:read"]
    assert "training_session_summary" in config.clients["local-dev"].tools
    brain = config.backends["brain"]
    assert brain.tool_scope is None
    assert brain.tools == {
        "search": "brain_search",
        "read_entry": "brain_read_entry",
        "open_items": "brain_open_items",
    }
    assert "add_entry" not in brain.tools
    assert brain.default_tool_scopes == ("brain:training:read", "brain:health:read")
    assert brain.key_env == "GATEWAY_KEY_BRAIN"
    claude = config.clients["claude"]
    assert claude.scopes == frozenset({"training:read", "brain:training:read", "brain:health:read",
                                       "financas:read", "financas:write"})
    assert {"brain_search", "brain_read_entry", "brain_open_items"} <= claude.tools
    financas = config.backends["financas"]
    assert financas.tools == {
        "pending_review": "financas_pending_review",
        "confirm_capture": "financas_confirm_capture",
        "discard_capture": "financas_discard_capture",
    }
    assert financas.scopes_for_tool("pending_review") == ("financas:read",)
    assert financas.scopes_for_tool("confirm_capture") == ("financas:write",)
    assert financas.scopes_for_tool("discard_capture") == ("financas:write",)
    assert financas.key_env == "GATEWAY_KEY_FINANCAS"
    assert set(financas.tools.values()) <= claude.tools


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


@pytest.mark.parametrize("value", ["", "short", "k" * 32, "not base64url!" * 4, "a+b/" * 12])
def test_keys_must_be_base64url_of_32_bytes(value):
    # "k" * 32 is 32 characters but decodes to 24 bytes, so it is refused.
    config = parse_config(base_config())
    with pytest.raises(ConfigError, match="base64url of at least 32 bytes"):
        load_backend_keys(config, {"GATEWAY_KEY_TRAINING": value})


def test_key_is_decoded_with_or_without_padding():
    config = parse_config(base_config())
    raw = bytes(range(32))
    encoded = base64.urlsafe_b64encode(raw).decode()
    for value in (encoded, encoded.rstrip("=")):
        assert load_backend_keys(config, {"GATEWAY_KEY_TRAINING": value})["training"] == raw


# --- assertion (ADR 005) -------------------------------------------------------

def signed(key: bytes, **overrides) -> str:
    args = dict(audience="training", subject="local-dev", scopes=["training:read"], method="tools/call",
                name="session_summary")
    args.update(overrides)
    return assertion.sign(key, **args)


@pytest.fixture(params=[example_identity, financas_identity], ids=["example", "financas"])
def identity(request):
    """Each copy of the verifier, with its own IdentityError and ReplayCache (ADR 005, 009)."""
    return request.param


def check(identity, header: str | None, keys: list[bytes], **overrides):
    args = dict(audience="training", method="tools/call", name="session_summary",
                required_scope="training:read", replay=identity.ReplayCache())
    args.update(overrides)
    return identity.verify(header, keys, **args)


def test_gateway_assertion_verifies_in_backend(identity):
    key = new_key().encode()
    claims = check(identity, signed(key), [key])
    assert claims["sub"] == "local-dev" and claims["iss"] == "mcp-gateway" and claims["v"] == 1
    assert claims["exp"] - claims["iat"] == 60


# Test vector of the training backend's ADR 0012 (fictional key). The gateway
# must produce exactly these bytes, so both sides are proven to agree.
VECTOR_KEY_ENV = "ZmljdGlvbmFsLXRlc3Qta2V5LWZvci1hZHItMDAxMiE"  # gitleaks:allow (fictional, public vector)
VECTOR_PAYLOAD = (b'{"v":1,"iss":"mcp-gateway","aud":"training","sub":"example-client",'
                  b'"scopes":["training:read"],"iat":1800000000,"exp":1800000060,'
                  b'"jti":"example-jti-1","method":"tools/list"}')
VECTOR_SIGNATURE = "1YjTd0AF3zyWehFI2dcxdNXW41XfWIgkSkWEv6HRcH0"


def test_assertion_matches_training_adr_0012_test_vector(identity):
    key = assertion.decode_key(VECTOR_KEY_ENV)
    assert key == b"fictional-test-key-for-adr-0012!"
    header = assertion.sign(key, audience="training", subject="example-client", scopes=["training:read"],
                            method="tools/list", now=1_800_000_000, jti="example-jti-1")
    payload, signature = header.split(".")
    assert base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)) == VECTOR_PAYLOAD
    assert signature == VECTOR_SIGNATURE
    assert "=" not in header
    claims = check(identity, header, [key], method="tools/list", name=None, now=1_800_000_010)
    assert claims["sub"] == "example-client"


def test_backend_key_config_loads_the_vector_key():
    config = parse_config(base_config())
    keys = load_backend_keys(config, {"GATEWAY_KEY_TRAINING": VECTOR_KEY_ENV})
    assert keys["training"] == b"fictional-test-key-for-adr-0012!"


def test_header_method_and_name_must_match_body(identity):
    key = new_key().encode()
    with pytest.raises(identity.IdentityError, match="identity.wrong_call"):
        check(identity, signed(key), [key], header_method="tools/list")
    with pytest.raises(identity.IdentityError, match="identity.wrong_call"):
        check(identity, signed(key), [key], header_name="weekly_cardio")
    assert check(identity, signed(key), [key], header_method="tools/call", header_name="session_summary")


def test_each_signature_has_a_fresh_jti(identity):
    key = new_key().encode()
    replay = identity.ReplayCache()
    check(identity, signed(key), [key], replay=replay)
    check(identity, signed(key), [key], replay=replay)  # a new attempt is a new assertion, not a replay


def tampered(header: str) -> str:
    """The same assertion with another first character in the signature, so it always changes."""
    payload, signature = header.split(".")
    return f"{payload}.{'B' if signature[0] == 'A' else 'A'}{signature[1:]}"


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
def test_backend_refusals(identity, case, code, status):
    key = new_key().encode()
    header = {
        "missing": None,
        "other_key": signed(new_key().encode()),
        "tampered": tampered(signed(key)),
        "audience": signed(key, audience="brain"),
        "expired": signed(key, now=1_000_000),
        "other_tool": signed(key, name="weekly_cardio"),
        "other_method": signed(key, method="prompts/get"),
        "no_scope": signed(key, scopes=["training:write"]),
    }[case]
    with pytest.raises(identity.IdentityError) as caught:
        check(identity, header, [key])
    assert (caught.value.code, caught.value.status) == (code, status)


def test_backend_accepts_previous_key_and_refuses_replay(identity):
    old, new = new_key().encode(), new_key().encode()
    header = signed(old)
    replay = identity.ReplayCache()
    check(identity, header, [new, old], replay=replay)
    with pytest.raises(identity.IdentityError, match="identity.replayed"):
        check(identity, header, [new, old], replay=replay)


def test_auth_signs_each_request_for_its_own_method(identity):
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
        claims = check(identity, signed_request.headers[assertion.HEADER], [key], method=method, name=name)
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


BRAIN_SCOPES = [
    "brain:training:read", "brain:health:read", "brain:training:write", "brain:health:write",
]
BRAIN_TOOLS = ["search", "read_entry", "open_items", "add_entry"]
PUBLIC_BRAIN = ["brain_search", "brain_read_entry", "brain_open_items", "brain_add_entry"]


OTHER_UNAVAILABLE = {"tool": "search", "notice": "The other fictional backend is unavailable."}


def brain_table() -> dict:
    """Phase-1 names plus one write tool, so per-tool lists and the default can differ."""
    return {
        "url": "http://brain.internal.example.invalid/mcp",
        "prefix": "brain",
        "key_env": "GATEWAY_KEY_BRAIN",
        "scopes": list(BRAIN_SCOPES),
        "default_tool_scopes": ["brain:training:read", "brain:health:read"],
        "tools": list(BRAIN_TOOLS),
        "tool_scopes": {
            # Narrower than the default: health read does not allow search.
            "search": ["brain:training:read"],
            "add_entry": ["brain:training:write", "brain:health:write"],
        },
        "prompts": [],
        "resource_schemes": ["records"],
        "unavailable": {"tool": "read_entry", "notice": "The fictional records are unavailable."},
    }


def two_backend_view(client_scopes: list[str]) -> ClientView:
    data = base_config()
    data["backends"]["brain"] = brain_table()
    data["clients"]["local-dev"]["scopes"] = client_scopes
    data["clients"]["local-dev"]["tools"] = [
        "training_session_summary", "training_exercise_progression", "training_constraints",
        "training_cycle_state", *PUBLIC_BRAIN,
    ]
    config = parse_config(data)
    catalog = build_catalog(config, {
        "training": snapshot(),
        "brain": BackendSnapshot(instructions="Fictional brain. Call search.",
                                 tools=[tool(name) for name in BRAIN_TOOLS]),
    })
    return ClientView(client=config.clients["local-dev"], config=config, catalog=catalog)


def test_per_tool_any_of_allows_one_match_and_denies_the_rest():
    health = two_backend_view(["brain:health:read", "brain:health:write"])
    assert health.tool("brain_search") is None
    assert health.tool("brain_add_entry") is not None
    assert health.tool("brain_add_entry").original == "add_entry"
    training_write = two_backend_view(["brain:training:read", "brain:training:write"])
    assert training_write.tool("brain_search") is not None
    assert training_write.tool("brain_add_entry") is not None
    read_only = two_backend_view(["brain:training:read"])
    assert read_only.tool("brain_add_entry") is None


def test_unlisted_tool_uses_the_backend_default():
    # read_entry and open_items are not in tool_scopes, so either read scope allows them.
    health_only = two_backend_view(["brain:health:read"])
    assert health_only.tool("brain_read_entry") is not None
    assert health_only.tool("brain_open_items") is not None
    assert health_only.tool("brain_search") is None
    assert {t.name for t in health_only.tools()} == {"brain_read_entry", "brain_open_items"}


def test_write_scope_does_not_satisfy_a_read_list():
    # ADR 002 rejects this grant. A token that still carried only the write scope
    # must not pass a read list: the gateway does not expand write into read.
    view_ok = two_backend_view(["brain:training:read", "brain:training:write"])
    write_only = dataclasses.replace(view_ok.client, scopes=frozenset({"brain:training:write"}))
    narrowed = ClientView(client=write_only, config=view_ok.config, catalog=view_ok.catalog)
    assert narrowed.tool("brain_search") is None
    assert narrowed.tool("brain_read_entry") is None
    assert narrowed.tool("brain_add_entry") is not None
    assert {t.name for t in narrowed.tools()} == {"brain_add_entry"}


def test_legacy_tool_scope_still_gates_every_tool():
    config = parse_config(base_config())
    backend = config.backends["training"]
    assert backend.tool_scope == "training:read"
    assert backend.default_tool_scopes == ("training:read",)
    assert backend.scopes_for_tool("cycle_state") == ("training:read",)
    hidden = view(base_config(scopes=[]))
    assert hidden.tools() == []
    assert hidden.tool("training_cycle_state") is None
    data = base_config()
    del data["backends"]["training"]["tool_scope"]
    data["backends"]["training"]["default_tool_scopes"] = ["training:read"]
    listed = view(data)
    assert {t.name for t in listed.tools()} == {
        "training_session_summary", "training_exercise_progression",
        "training_constraints", "training_cycle_state",
    }


def test_tools_list_hides_what_the_caller_cannot_call():
    both = two_backend_view(["training:read", "brain:health:read"])
    names = {t.name for t in both.tools()}
    assert "brain_search" not in names and "brain_add_entry" not in names
    assert {"brain_read_entry", "brain_open_items", "training_session_summary"} <= names
    assert "Backend: brain" in both.instructions()
    training_only = two_backend_view(["training:read"])
    assert all(not name.startswith("brain_") for name in {t.name for t in training_only.tools()})
    assert training_only.tool("brain_read_entry") is None
    assert "Backend: brain" not in training_only.instructions()


def _assertion_payload(header: str) -> dict:
    encoded, _signature = header.split(".")
    raw = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
    return json.loads(raw)


def test_assertion_scopes_stay_inside_one_backend():
    # server.py forwards scopes_for(backend) on tools/call, prompts/get and resources/read.
    client_scopes = ["training:read", "brain:training:read", "brain:health:read", "brain:training:write"]
    v = two_backend_view(client_scopes)
    assert v.scopes_for("training") == ["training:read"]
    assert v.scopes_for("brain") == ["brain:health:read", "brain:training:read", "brain:training:write"]
    assert set(v.scopes_for("training")).isdisjoint(v.scopes_for("brain"))
    key = new_key().encode()
    for backend, name in (("training", "session_summary"), ("brain", "search")):
        header = assertion.sign(
            key, audience=backend, subject=v.client_id, scopes=v.scopes_for(backend),
            method="tools/call", name=name,
        )
        payload = _assertion_payload(header)
        assert payload["aud"] == backend
        assert payload["scopes"] == v.scopes_for(backend)
    brain_only = two_backend_view(["brain:health:read"])
    assert brain_only.scopes_for("training") == []
    discovery = v.config.backends["brain"].discovery_scopes()
    assert discovery == [
        "brain:health:read", "brain:health:write", "brain:training:read", "brain:training:write",
    ]


@pytest.mark.parametrize("mutate, message", [
    (lambda table: table.__setitem__("tool_scope", "brain:training:read"), "not both"),
    (lambda table: table.__setitem__("tool_scopes", {"missing": ["brain:training:read"]}), "not in 'tools'"),
    (lambda table: table.__setitem__("tool_scopes", {"search": ["training:read"]}), "outside this backend"),
    (lambda table: table.__setitem__("tool_scopes", {"search": []}), "non-empty"),
    (lambda table: table.__setitem__("tool_scopes", {"search": ["brain:training:read", "brain:training:read"]}),
     "duplicates"),
])
def test_per_tool_scope_config_is_refused_when_inconsistent(mutate, message):
    data = base_config()
    table = brain_table()
    mutate(table)
    data["backends"]["brain"] = table
    with pytest.raises(ConfigError, match=message):
        parse_config(data)


def test_backend_without_a_tool_scope_form_is_refused():
    data = base_config()
    del data["backends"]["training"]["tool_scope"]
    with pytest.raises(ConfigError, match="is required"):
        parse_config(data)


def test_client_without_backend_scope_sees_nothing_of_it():
    data = base_config()
    data["backends"]["other"] = {"url": "http://127.0.0.1:1/mcp", "prefix": "other", "key_env": "K2",
                                 "scopes": ["other:read"], "tool_scope": "other:read", "tools": ["search"],
                                 "resource_schemes": ["other"], "unavailable": OTHER_UNAVAILABLE}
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


def test_a_resource_scheme_of_another_backend_is_refused():
    data = base_config()
    data["backends"]["other"] = {"url": "http://127.0.0.1:1/mcp", "prefix": "other", "key_env": "K2",
                                 "scopes": ["other:read"], "tool_scope": "other:read", "tools": ["search"],
                                 "resource_schemes": ["other"], "unavailable": OTHER_UNAVAILABLE}
    config = parse_config(data)
    clash = BackendSnapshot(tools=[tool("search")], resources=[types.Resource(name="n", uri="notes://b")])
    with pytest.raises(CatalogError, match="scheme 'notes'"):
        build_catalog(config, {"training": snapshot(), "other": clash})


def test_a_missing_configured_tool_is_refused():
    with pytest.raises(CatalogError, match="does not offer"):
        view(snap=snapshot(tools=[tool("session_summary")]))


def test_instructions_are_truncated_at_limit():
    data = base_config()
    data["gateway"]["instructions_limit"] = 600
    text = view(data, snapshot(instructions="word " * 500)).instructions()
    assert len(text) <= 600 and text.endswith(TRUNCATION_MARKER)


# --- start-up refusals -----------------------------------------

def args(**overrides) -> argparse.Namespace:
    values = dict(config=str(ROOT / "gateway.example.toml"), host="127.0.0.1", port=8080,
                  insecure_dev=True, dev_client="local-dev")
    values.update(overrides)
    return argparse.Namespace(**values)


@pytest.mark.parametrize("overrides, message", [
    ({"insecure_dev": False}, "choose one mode"),
    ({"dev_client": None}, "choose one mode"),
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


def mode_args(**overrides) -> argparse.Namespace:
    values = dict(config=str(ROOT / "gateway.example.toml"), host="0.0.0.0", port=8080, insecure_dev=False,
                  dev_client=None, private_no_auth=False, private_client=None, allowed_host=[],
                  public_url=None, auth_db=None)
    values.update(overrides)
    return argparse.Namespace(**values)


@pytest.mark.parametrize("overrides, message", [
    ({"private_no_auth": True}, "needs --private-client"),
    ({"private_no_auth": True, "private_client": "someone-else"}, "not in the configuration"),
    ({"private_no_auth": True, "private_client": "local-dev", "public_url": "https://gateway.example.invalid"},
     "cannot be combined"),
    ({"private_no_auth": True, "private_client": "local-dev", "auth_db": "/data/auth/auth.db"}, "cannot be combined"),
    ({"insecure_dev": True, "dev_client": "local-dev", "host": "127.0.0.1", "private_no_auth": True},
     "cannot be combined"),
    ({"insecure_dev": True, "dev_client": "local-dev", "host": "127.0.0.1",
      "public_url": "https://gateway.example.invalid"}, "cannot be combined"),
])
def test_mode_refusals(overrides, message):
    config = load_config(ROOT / "gateway.example.toml")
    with pytest.raises(StartupRefused, match=message):
        check_mode(mode_args(**overrides), config, PRIVATE_ENV)


PRIVATE_ENV = {"GATEWAY_PRIVATE_TOKEN": "p" * 40}


@pytest.mark.parametrize("env, message", [
    ({}, "GATEWAY_PRIVATE_TOKEN must hold at least 32"),
    ({"GATEWAY_PRIVATE_TOKEN": "short"}, "GATEWAY_PRIVATE_TOKEN must hold at least 32"),
    ({**PRIVATE_ENV, "GITHUB_CLIENT_SECRET": "x"}, "must not receive OAuth secrets"),
    ({**PRIVATE_ENV, "GATEWAY_TOKEN_PEPPER": "x" * 40}, "must not receive OAuth secrets"),
])
def test_private_listener_needs_a_token_and_no_oauth_secrets(env, message):
    config = load_config(ROOT / "gateway.example.toml")
    with pytest.raises(StartupRefused, match=message) as refused:
        check_mode(mode_args(private_no_auth=True, private_client="local-dev"), config, env)
    assert "x" * 40 not in str(refused.value)


def test_private_listener_binds_any_address_and_accepts_tunnel_hosts():
    config = load_config(ROOT / "gateway.example.toml")
    mode = check_mode(mode_args(private_no_auth=True, private_client="local-dev",
                                allowed_host=["gateway-private:8080"]), config, PRIVATE_ENV)
    assert mode.name == "private" and mode.client_id == "local-dev"
    assert mode.private_token == "p" * 40
    assert {"127.0.0.1:*", "localhost:*", "gateway-private:8080"} <= set(mode.allowed_hosts)


def test_oauth_mode_accepts_only_the_public_host(tmp_path):
    config = load_config(ROOT / "gateway.example.toml")
    env = {"GITHUB_CLIENT_ID": "example-client-id", "GITHUB_CLIENT_SECRET": "example-secret",
           "ALLOWED_GITHUB_USER_ID": "10000001", "GATEWAY_TOKEN_PEPPER": "x" * 40}
    mode = check_mode(mode_args(public_url="https://gateway.example.invalid", auth_db=str(tmp_path / "a.db")),
                      config, env)
    assert mode.name == "oauth"
    assert mode.allowed_hosts == ["gateway.example.invalid"]
    assert mode.allowed_origins == ["https://gateway.example.invalid"]
    assert mode.auth.resource_server_url == "https://gateway.example.invalid/mcp"
