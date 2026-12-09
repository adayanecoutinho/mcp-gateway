"""Deploy layout: only the gateway is routed, the private listener stays private, auth.db is prepared."""

from __future__ import annotations

import copy
import importlib.util
import json
import sys

import pytest
import yaml

from conftest import ROOT

EXAMPLE = ROOT / "docker-compose.example.yml"


def load_module():
    spec = importlib.util.spec_from_file_location("check_deploy", ROOT / "scripts" / "check_deploy.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["check_deploy"] = module
    spec.loader.exec_module(module)
    return module


check_deploy = load_module()


@pytest.fixture
def compose() -> dict:
    return yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))


def without_labels(data: dict) -> dict:
    data = copy.deepcopy(data)
    data["services"]["mcp-gateway"].pop("labels")
    return data


def test_example_passes_the_public_stage(compose):
    assert check_deploy.check(compose, "public") == []
    assert check_deploy.main([str(EXAMPLE)]) == 0


def test_private_only_stage_needs_no_labels_anywhere(compose):
    assert check_deploy.check(without_labels(compose), "private-only") == []
    assert any("private-only" in e for e in check_deploy.check(compose, "private-only"))
    assert any("must have proxy labels" in e for e in check_deploy.check(without_labels(compose), "public"))


@pytest.mark.parametrize("service", ["mcp-gateway-private", "treino-mcp-http"])
def test_proxy_labels_on_another_service_fail(compose, service):
    compose["services"][service]["labels"] = ["traefik.enable=true"]
    assert any(f"{service} must not have proxy labels" in e for e in check_deploy.check(compose))


@pytest.mark.parametrize("change, message", [
    (lambda s: s["mcp-gateway-private"].update(ports=["18080:8080"]), "on 127.0.0.1 only"),
    (lambda s: s["mcp-gateway-private"].update(networks=["proxy", "mcp-internal"]), "proxy network"),
    (lambda s: s["mcp-gateway-private"].update(command=["--config", "x"]), "--private-no-auth"),
    (lambda s: s["treino-mcp-http"].update(ports=["8000:8000"]), "must not publish a port"),
    (lambda s: s["mcp-gateway"].update(ports=["8080:8080"]), "must not publish a port"),
    (lambda s: s["mcp-gateway"]["command"].remove("--auth-db"), "OAuth mode"),
    (lambda s: s["mcp-gateway"].update(volumes=[]), "/data/auth"),
    (lambda s: s["mcp-gateway"]["command"].append("--private-no-auth"), "must not run --private-no-auth"),
    (lambda s: s["mcp-gateway-private"]["command"].append("--insecure-dev-no-auth"), "local development only"),
])
def test_layout_mistakes_fail(compose, change, message):
    change(compose["services"])
    assert any(message in e for e in check_deploy.check(compose)), check_deploy.check(compose)


def test_reads_compose_config_json_without_yaml(compose, tmp_path, capsys):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(compose), "utf-8")
    assert check_deploy.main([str(path)]) == 0
    assert "ok: stage public" in capsys.readouterr().out


def test_unknown_stage_is_refused():
    with pytest.raises(SystemExit):
        check_deploy.main(["--stage", "nope", str(EXAMPLE)])


def test_dockerfile_prepares_the_auth_directory_for_an_unprivileged_user():
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "useradd --system --uid 10001" in text
    assert "chown gateway /data/auth" in text
    assert "chmod 700 /data/auth" in text
    assert "USER gateway" in text
    assert "HEALTHCHECK" in text and "/health" in text


def test_example_compose_holds_no_secret_value(compose):
    for name, service in compose["services"].items():
        for key, value in (service.get("environment") or {}).items():
            if any(word in key for word in ("SECRET", "PEPPER", "KEY", "USER_ID", "CLIENT_ID")):
                assert str(value).startswith("${"), f"{name}.{key} must come from the environment"
