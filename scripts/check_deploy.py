#!/usr/bin/env python3
"""Fail if the gateway deploy layout is wrong for the chosen stage (docs/deploy.md).

Input, one of:
  - a compose file (YAML, needs PyYAML);
  - the JSON of `docker compose config --format json` (`-` reads stdin);
  - with --inspect, the JSON of `docker inspect $(docker ps -q)`: the containers
    as they really run, including labels and networks a platform such as
    Coolify adds outside the compose file. Only environment variable names are
    read from it, never values.

Stages:
  private-only  Step 5. No service has proxy labels; the route is not open yet.
  public        Default, step 6. The public gateway is the only routed service.

Rules in both stages:
  - no service uses `network_mode` host, service:<name> or container:<name>;
  - only the public gateway (default name mcp-gateway) may have proxy labels
    (traefik.*, caddy.*, caddy_N.*, coolify.proxy*) or join a proxy network
    (default names: proxy, coolify);
  - the public gateway runs in OAuth mode (--public-url, --auth-db), mounts
    /data/auth (compose input), publishes no port and never runs a no-OAuth mode;
  - every service that runs --private-no-auth (also inside a shell string), whatever
    its name, publishes ports
    on 127.0.0.1 only, has GATEWAY_PRIVATE_TOKEN and no OAuth secret in its
    environment;
  - no service runs --insecure-dev-no-auth (local development only);
  - every other service publishes no port. A port without a published number or
    host address counts as published on every address.

Only service names and rule names are printed, never environment values.
"""

from __future__ import annotations

import argparse
import json
import re
import shlex
import sys
from pathlib import Path

PROXY_LABEL = re.compile(r"^(traefik|caddy(_\d+)?)([._]|$)|^coolify\.proxy", re.IGNORECASE)
DEFAULT_PUBLIC = "mcp-gateway"
DEFAULT_PROXY_NETWORKS = ("proxy", "coolify")
PRIVATE_FLAG = "--private-no-auth"
DEV_FLAG = "--insecure-dev-no-auth"
# Prefixes, so a shell string (`sh -c '... --private-no-auth'`) or an abbreviation
# from an older image still counts. The gateway itself refuses abbreviations.
PRIVATE_MARK = "--private-no"
DEV_MARK = "--insecure-dev"
# network_mode values that share another namespace: the host's, or another container's.
SHARED_NETWORK_MODES = re.compile(r"^(host|service:.+|container:.+)$")
PRIVATE_TOKEN_ENV = "GATEWAY_PRIVATE_TOKEN"
OAUTH_SECRET_ENV = ("GITHUB_CLIENT_SECRET", "GATEWAY_TOKEN_PEPPER")
STAGES = ("private-only", "public")


def _words(raw) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, str):
        try:
            return shlex.split(raw)
        except ValueError:
            return raw.split()
    return [str(part) for part in raw]


def _command(service: dict) -> list[str]:
    return _words(service.get("entrypoint")) + _words(service.get("command"))


def _label_keys(service: dict) -> list[str]:
    labels = service.get("labels") or []
    if isinstance(labels, dict):
        return [str(k) for k in labels]
    return [str(item).split("=", 1)[0] for item in labels]


def _has_proxy_labels(service: dict) -> bool:
    return any(PROXY_LABEL.search(key.strip()) for key in _label_keys(service))


def _networks(service: dict) -> list[str]:
    networks = service.get("networks") or []
    return [str(n) for n in networks] if isinstance(networks, (dict, list)) else []


def _env_names(service: dict) -> set[str]:
    env = service.get("environment") or {}
    if isinstance(env, dict):
        return {str(k) for k in env}
    return {str(item).split("=", 1)[0] for item in env}


def _published(service: dict) -> list[tuple[str, str]]:
    """(host_ip, published) per published port; host_ip '' means every address."""
    found: list[tuple[str, str]] = []
    for port in service.get("ports") or []:
        if isinstance(port, dict):
            # No `published` means Docker picks an ephemeral port: still published.
            found.append((str(port.get("host_ip") or ""), str(port.get("published") or "ephemeral")))
            continue
        text = str(port).split("/")[0]
        if text.startswith("["):  # [::1]:18080:8080
            host, _, rest = text[1:].partition("]:")
            found.append((host, rest.split(":")[0]))
            continue
        parts = text.split(":")
        if len(parts) >= 3:
            found.append((parts[0], parts[1]))
        elif len(parts) == 2:
            found.append(("", parts[0]))
        else:
            found.append(("", "ephemeral"))  # a single port is published on every address
    return found


def _mount_targets(service: dict) -> list[str]:
    targets = []
    for volume in service.get("volumes") or []:
        if isinstance(volume, dict):
            targets.append(str(volume.get("target") or ""))
        else:
            parts = str(volume).split(":")
            targets.append(parts[1] if len(parts) > 1 else parts[0])
    return targets


def check(compose: dict, stage: str = "public", *, public_name: str = DEFAULT_PUBLIC,
          proxy_networks: tuple[str, ...] = DEFAULT_PROXY_NETWORKS, check_mounts: bool = True) -> list[str]:
    if stage not in STAGES:
        raise ValueError(f"unknown stage: {stage}")
    services = compose.get("services") or {}
    errors: list[str] = []

    for name, service in services.items():
        service = service or {}
        command = _command(service)
        text = " ".join(command)
        private = PRIVATE_MARK in text
        network_mode = str(service.get("network_mode") or "")
        if SHARED_NETWORK_MODES.match(network_mode):
            errors.append(f"{name} must not use network_mode {network_mode}: it shares another network namespace")
        if DEV_MARK in text:
            errors.append(f"{name} must not run {DEV_FLAG} (local development only)")
        if name == public_name:
            continue
        if _has_proxy_labels(service):
            errors.append(f"{name} must not have proxy labels: only {public_name} is routed")
        joined = sorted(set(_networks(service)) & set(proxy_networks))
        if joined:
            errors.append(f"{name} must not join the proxy network ({', '.join(joined)})")
        if private:
            for host_ip, published in _published(service):
                if host_ip != "127.0.0.1":
                    errors.append(f"{name} runs {PRIVATE_FLAG} and must publish port {published} on 127.0.0.1 only")
            envs = _env_names(service)
            if PRIVATE_TOKEN_ENV not in envs:
                errors.append(f"{name} runs {PRIVATE_FLAG} and needs {PRIVATE_TOKEN_ENV} in its environment")
            leaked = sorted(envs & set(OAUTH_SECRET_ENV))
            if leaked:
                errors.append(f"{name} runs {PRIVATE_FLAG} and must not receive OAuth secrets ({', '.join(leaked)})")
        elif _published(service):
            errors.append(f"{name} must not publish a port")

    public = services.get(public_name)
    if public is None:
        errors.append(f"missing service: {public_name}")
        return errors
    command = _command(public)
    for flag in ("--public-url", "--auth-db"):
        if flag not in command:
            errors.append(f"{public_name} must run in OAuth mode ({flag})")
    if PRIVATE_MARK in " ".join(command):
        errors.append(f"{public_name} must not run {PRIVATE_FLAG}")
    if check_mounts and "/data/auth" not in _mount_targets(public):
        errors.append(f"{public_name} must mount a persistent volume at /data/auth")
    if _published(public):
        errors.append(f"{public_name} must not publish a port: the proxy reaches it on its network")
    labelled = _has_proxy_labels(public)
    if stage == "public" and not labelled:
        errors.append(f"{public_name} must have proxy labels in stage public")
    if stage == "private-only" and labelled:
        errors.append(f"{public_name} must not have proxy labels in stage private-only")
    return errors


def from_inspect(containers: list[dict]) -> dict:
    """Turn `docker inspect` output into the compose shape `check` reads. Env values are dropped."""
    services: dict[str, dict] = {}
    for container in containers:
        config = container.get("Config") or {}
        host = container.get("HostConfig") or {}
        labels = config.get("Labels") or {}
        name = labels.get("com.docker.compose.service") or str(container.get("Name") or "").lstrip("/")
        ports = []
        for target, bindings in (host.get("PortBindings") or {}).items():
            for binding in bindings or [{}]:
                ports.append({"target": target, "host_ip": binding.get("HostIp") or "",
                              "published": binding.get("HostPort") or ""})
        services[name] = {
            "entrypoint": config.get("Entrypoint") or [],
            "command": config.get("Cmd") or [],
            "labels": labels,
            "network_mode": host.get("NetworkMode") or "",
            "networks": list(((container.get("NetworkSettings") or {}).get("Networks") or {}).keys()),
            "ports": ports,
            "environment": {item.split("=", 1)[0]: None for item in config.get("Env") or []},
        }
    return {"services": services}


def _load(path: str) -> dict | list:
    text = sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8")
    try:
        return json.loads(text)
    except ValueError:
        pass
    try:
        import yaml
    except ImportError:
        print("error: a YAML file needs PyYAML; or pipe `docker compose config --format json`", file=sys.stderr)
        raise SystemExit(2) from None
    return yaml.safe_load(text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="check_deploy", description=__doc__.splitlines()[0], allow_abbrev=False)
    parser.add_argument("source", nargs="?", default="docker-compose.example.yml",
                        help="compose file, compose config JSON, or docker inspect JSON with --inspect")
    parser.add_argument("--stage", choices=STAGES, default="public")
    parser.add_argument("--inspect", action="store_true", help="the source is `docker inspect` output")
    parser.add_argument("--public-service", default=DEFAULT_PUBLIC, help="name of the routed gateway service")
    defaults = ", ".join(DEFAULT_PROXY_NETWORKS)
    parser.add_argument("--proxy-network", action="append",
                        help=f"name of a reverse proxy network (repeatable; default: {defaults})")
    args = parser.parse_args(argv)
    data = _load(args.source)
    compose = from_inspect(data) if args.inspect else data
    errors = check(compose, args.stage, public_name=args.public_service,
                   proxy_networks=tuple(args.proxy_network or DEFAULT_PROXY_NETWORKS),
                   check_mounts=not args.inspect)
    for item in errors:
        print(f"FAIL: {item}", file=sys.stderr)
    if not errors:
        print(f"ok: stage {args.stage}")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
