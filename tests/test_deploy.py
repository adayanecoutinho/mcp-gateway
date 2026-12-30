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


@pytest.mark.parametrize("service", ["mcp-gateway-private", "treino-mcp-http", "financas-mcp-http"])
def test_proxy_labels_on_another_service_fail(compose, service):
    compose["services"][service]["labels"] = ["traefik.enable=true"]
    assert any(f"{service} must not have proxy labels" in e for e in check_deploy.check(compose))


@pytest.mark.parametrize("change, message", [
    (lambda s: s["mcp-gateway-private"].update(ports=["18080:8080"]), "on 127.0.0.1 only"),
    (lambda s: s["mcp-gateway-private"].update(networks=["proxy", "mcp-internal"]), "proxy network"),
    (lambda s: s["mcp-gateway-private"].update(command=["--config", "x"]), "must not publish a port"),
    (lambda s: s["treino-mcp-http"].update(ports=["8000:8000"]), "must not publish a port"),
    (lambda s: s["mcp-gateway"].update(ports=["8080:8080"]), "must not publish a port"),
    (lambda s: s["mcp-gateway"]["command"].remove("--auth-db"), "OAuth mode"),
    (lambda s: s["mcp-gateway"].update(volumes=[]), "/data/auth"),
    (lambda s: s["mcp-gateway"]["command"].append("--private-no-auth"), "must not run --private-no-auth"),
    (lambda s: s["mcp-gateway-private"]["command"].append("--insecure-dev-no-auth"), "local development only"),
    # Review A1: layouts the first version of the check let through.
    (lambda s: s["mcp-gateway-private"].update(network_mode="host"), "network_mode host"),
    (lambda s: s["treino-mcp-http"].update(network_mode="host"), "network_mode host"),
    # Review round 2 (R2-2).
    (lambda s: s["mcp-gateway-private"].update(network_mode="service:mcp-gateway"), "network_mode service:"),
    (lambda s: s["treino-mcp-http"].update(network_mode="container:proxy-1"), "network_mode container:"),
    (lambda s: s["mcp-gateway-private"].update(
        command="sh -c 'mcp-gateway --config /etc/g.toml --private-no-auth --private-client claude'",
        ports=["18080:8080"]), "on 127.0.0.1 only"),
    (lambda s: s["mcp-gateway-private"].update(command=["--private-no", "--private-cl", "claude"],
                                               ports=["18080:8080"]), "on 127.0.0.1 only"),
    (lambda s: s["mcp-gateway"].update(command="mcp-gateway --public-url x --auth-db y --private-no-auth"),
     "must not run --private-no-auth"),
    (lambda s: s["mcp-gateway-private"].update(ports=[{"target": 8080}]), "on 127.0.0.1 only"),
    (lambda s: s["mcp-gateway-private"].update(ports=[{"target": 8080, "published": "18080"}]), "on 127.0.0.1 only"),
    (lambda s: s["mcp-gateway-private"].update(ports=["8080"]), "on 127.0.0.1 only"),
    (lambda s: s["treino-mcp-http"].update(ports=[{"target": 8000, "protocol": "tcp"}]), "must not publish a port"),
    (lambda s: s["mcp-gateway-private"].update(labels={"caddy_0": "gateway.example.invalid"}), "proxy labels"),
    (lambda s: s["mcp-gateway-private"].update(labels=["caddy_1.reverse_proxy={{upstreams 8080}}"]), "proxy labels"),
    (lambda s: s["mcp-gateway-private"].update(labels=["caddy=gateway.example.invalid"]), "proxy labels"),
    (lambda s: s["mcp-gateway-private"].update(labels={"coolify.proxy": "true"}), "proxy labels"),
    (lambda s: s["mcp-gateway-private"].update(networks=["coolify"]), "proxy network"),
    (lambda s: s["mcp-gateway-private"]["environment"].pop("GATEWAY_PRIVATE_TOKEN"), "needs GATEWAY_PRIVATE_TOKEN"),
    (lambda s: s["mcp-gateway-private"]["environment"].update(GATEWAY_TOKEN_PEPPER="${GATEWAY_TOKEN_PEPPER}"),
     "must not receive OAuth secrets"),
])
def test_layout_mistakes_fail(compose, change, message):
    change(compose["services"])
    assert any(message in e for e in check_deploy.check(compose)), check_deploy.check(compose)


def test_private_rules_follow_the_flag_not_the_service_name(compose):
    services = compose["services"]
    renamed = services.pop("mcp-gateway-private")
    renamed["ports"] = ["0.0.0.0:18080:8080"]
    renamed["labels"] = ["caddy_0=gateway.example.invalid"]
    services["gateway-tunnel"] = renamed
    errors = check_deploy.check(compose)
    assert any("gateway-tunnel runs --private-no-auth and must publish port 18080 on 127.0.0.1 only" in e
               for e in errors), errors
    assert any("gateway-tunnel must not have proxy labels" in e for e in errors)


def test_proxy_network_name_is_configurable(compose, tmp_path):
    compose["services"]["treino-mcp-http"]["networks"] = ["edge", "mcp-internal"]
    assert check_deploy.check(compose) == []
    errors = check_deploy.check(compose, proxy_networks=("edge",))
    assert any("treino-mcp-http must not join the proxy network (edge)" in e for e in errors), errors
    path = tmp_path / "config.json"
    path.write_text(json.dumps(compose), "utf-8")
    assert check_deploy.main([str(path), "--proxy-network", "edge"]) == 1


def test_public_service_name_is_configurable(compose):
    compose["services"]["gateway"] = compose["services"].pop("mcp-gateway")
    assert any("missing service: mcp-gateway" in e for e in check_deploy.check(compose))
    assert check_deploy.check(compose, public_name="gateway") == []


def inspect_container(service: str, *, cmd, labels=None, env=(), bindings=None, mode="mcp-internal",
                      networks=("mcp-internal",)) -> dict:
    return {
        "Name": f"/stack-{service}-1",
        "Config": {"Cmd": list(cmd), "Entrypoint": ["mcp-gateway"], "Env": list(env),
                   "Labels": {"com.docker.compose.service": service, **(labels or {})}},
        "HostConfig": {"NetworkMode": mode, "PortBindings": bindings or {}},
        "NetworkSettings": {"Networks": {n: {} for n in networks}},
    }


def test_docker_inspect_shows_what_really_runs(tmp_path, capsys):
    public = inspect_container(
        "mcp-gateway", cmd=["--public-url", "https://gateway.example.invalid", "--auth-db", "/data/auth/auth.db"],
        labels={"traefik.enable": "true"}, networks=("coolify", "mcp-internal"))
    private = inspect_container(
        "mcp-gateway-private", cmd=["--private-no-auth", "--private-client", "claude"],
        env=["GATEWAY_PRIVATE_TOKEN=fictional-value-never-printed"],
        bindings={"8080/tcp": [{"HostIp": "127.0.0.1", "HostPort": "18080"}]})
    path = tmp_path / "inspect.json"
    path.write_text(json.dumps([public, private]), "utf-8")
    assert check_deploy.main([str(path), "--inspect"]) == 0

    # A platform added a label and bound the port on every address.
    private["Config"]["Labels"]["caddy_0"] = "gateway.example.invalid"
    private["HostConfig"]["PortBindings"] = {"8080/tcp": [{"HostIp": "", "HostPort": "32768"}]}
    path.write_text(json.dumps([public, private]), "utf-8")
    assert check_deploy.main([str(path), "--inspect"]) == 1
    err = capsys.readouterr().err
    assert "mcp-gateway-private must not have proxy labels" in err
    assert "publish port 32768 on 127.0.0.1 only" in err
    assert "fictional-value-never-printed" not in err


def test_docker_inspect_catches_host_networking(tmp_path):
    private = inspect_container("mcp-gateway-private", cmd=["--private-no-auth"], mode="host", networks=("host",),
                                env=["GATEWAY_PRIVATE_TOKEN=x"])
    errors = check_deploy.check(check_deploy.from_inspect([private]), check_mounts=False)
    assert any("network_mode host" in e for e in errors), errors


def test_bridge_and_named_network_modes_pass(compose):
    compose["services"]["treino-mcp-http"]["network_mode"] = "bridge"
    assert check_deploy.check(compose) == []


def test_command_as_shell_string_keeps_the_public_gateway_rules(compose):
    gateway = compose["services"]["mcp-gateway"]
    gateway["command"] = " ".join(gateway["command"])
    assert check_deploy.check(compose) == []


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


def test_no_container_check_depends_on_the_backends():
    """Exactly /health: with /health/services a backend that is down would mark the container as unhealthy (ADR 011)."""
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    healthcheck = text[text.index("HEALTHCHECK"):text.index("ENTRYPOINT")]
    assert "urlopen('http://127.0.0.1:8080/health', timeout=3)" in healthcheck
    assert "/health/services" not in text + EXAMPLE.read_text(encoding="utf-8")


def test_example_compose_hardens_the_gateway_containers(compose):
    for name in ("mcp-gateway", "mcp-gateway-private"):
        service = compose["services"][name]
        assert service["read_only"] is True and "/tmp" in service["tmpfs"]
        assert service["cap_drop"] == ["ALL"]
        assert "no-new-privileges:true" in service["security_opt"]
    private = compose["services"]["mcp-gateway-private"]
    assert private["profiles"] == ["private"] and private["restart"] == "no"
    command = compose["services"]["mcp-gateway"]["command"]
    # R2-3: the proxy subnet comes from the server, never a guessed default.
    assert command[command.index("--forwarded-allow-ips") + 1] == "${PROXY_SUBNET:?}"


def test_financas_backend_stays_internal_and_reads_its_token_from_a_file(compose):
    service = compose["services"]["financas-mcp-http"]
    assert service["entrypoint"] == ["financas-backend"]
    assert "ports" not in service and "labels" not in service
    assert service["networks"] == ["mcp-internal", "financas-review"]
    assert compose["networks"]["financas-review"]["internal"] is True
    assert "financas-review" not in compose["services"]["mcp-gateway"]["networks"]
    assert service["secrets"] == ["financas_review_token"]
    assert "FINANCAS_REVIEW_TOKEN" not in service["environment"]
    assert service["read_only"] is True and service["cap_drop"] == ["ALL"]
    # Not the image's gateway healthcheck on 8080: this backend has no /health.
    probe = service["healthcheck"]["test"][-1]
    assert "127.0.0.1:8000/mcp" in probe and "401" in probe


def test_example_compose_holds_no_secret_value(compose):
    for name, service in compose["services"].items():
        for key, value in (service.get("environment") or {}).items():
            if any(word in key for word in ("SECRET", "PEPPER", "KEY", "TOKEN", "USER_ID", "CLIENT_ID")):
                assert str(value).startswith("${"), f"{name}.{key} must come from the environment"
