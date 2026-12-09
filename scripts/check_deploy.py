#!/usr/bin/env python3
"""Fail if the gateway deploy layout is wrong for the chosen stage (docs/deploy.md).

Input: a compose file (YAML, needs PyYAML) or the JSON of `docker compose config
--format json` (standard library only; pass `-` to read it from stdin).

Stages:
  private-only  Step 5. No service has proxy labels; the route is not open yet.
  public        Default, step 6. mcp-gateway is the only service with proxy labels.

In both stages:
  - mcp-gateway runs in OAuth mode (--public-url and --auth-db), mounts /data/auth,
    publishes no port, and never runs a no-auth mode;
  - mcp-gateway-private runs --private-no-auth, has no proxy labels, is not on the
    proxy network, and publishes ports on 127.0.0.1 only;
  - no service runs --insecure-dev-no-auth (local development only);
  - every other service (the backends) has no proxy labels and no published port.

Only service names and rule names are printed, never environment values.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PROXY_HINTS = ("traefik.", "caddy.", "coolify.proxy")
PUBLIC = "mcp-gateway"
PRIVATE = "mcp-gateway-private"
PROXY_NETWORK = "proxy"
STAGES = ("private-only", "public")


def _command(service: dict) -> list[str]:
    raw = service.get("command") or []
    return raw.split() if isinstance(raw, str) else [str(part) for part in raw]


def _labels(service: dict) -> list[str]:
    labels = service.get("labels") or []
    if isinstance(labels, dict):
        return [f"{k}={v}" for k, v in labels.items()]
    return [str(item) for item in labels]


def _has_proxy_labels(service: dict) -> bool:
    text = " ".join(_labels(service)).lower()
    return any(hint in text for hint in PROXY_HINTS)


def _networks(service: dict) -> list[str]:
    networks = service.get("networks") or []
    return list(networks) if isinstance(networks, (dict, list)) else []


def _published(service: dict) -> list[tuple[str, str]]:
    """(host_ip, published) for each published port; host_ip is '' when unbound."""
    found: list[tuple[str, str]] = []
    for port in service.get("ports") or []:
        if isinstance(port, dict):
            if port.get("published") not in (None, ""):
                found.append((str(port.get("host_ip") or ""), str(port["published"])))
            continue
        parts = str(port).split(":")
        if len(parts) == 3:
            found.append((parts[0], parts[1]))
        elif len(parts) == 2:
            found.append(("", parts[0]))
        else:
            found.append(("", parts[0]))  # a single port is published on every address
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


def check(compose: dict, stage: str = "public") -> list[str]:
    if stage not in STAGES:
        raise ValueError(f"unknown stage: {stage}")
    services = compose.get("services") or {}
    errors: list[str] = []

    for name, service in services.items():
        service = service or {}
        command = _command(service)
        if "--insecure-dev-no-auth" in command:
            errors.append(f"{name} must not run --insecure-dev-no-auth (local development only)")
        if name == PUBLIC:
            continue
        if _has_proxy_labels(service):
            errors.append(f"{name} must not have proxy labels: only {PUBLIC} is routed")
        if name == PRIVATE:
            continue
        if _published(service):
            errors.append(f"{name} must not publish a port")

    public = services.get(PUBLIC)
    if public is None:
        errors.append(f"missing service: {PUBLIC}")
    else:
        command = _command(public)
        for flag in ("--public-url", "--auth-db"):
            if flag not in command:
                errors.append(f"{PUBLIC} must run in OAuth mode ({flag})")
        if "--private-no-auth" in command:
            errors.append(f"{PUBLIC} must not run --private-no-auth")
        if "/data/auth" not in _mount_targets(public):
            errors.append(f"{PUBLIC} must mount a persistent volume at /data/auth")
        if _published(public):
            errors.append(f"{PUBLIC} must not publish a port: the proxy reaches it on its network")
        labelled = _has_proxy_labels(public)
        if stage == "public" and not labelled:
            errors.append(f"{PUBLIC} must have proxy labels in stage public")
        if stage == "private-only" and labelled:
            errors.append(f"{PUBLIC} must not have proxy labels in stage private-only")

    private = services.get(PRIVATE)
    if private is not None:
        if "--private-no-auth" not in _command(private):
            errors.append(f"{PRIVATE} must run --private-no-auth")
        if PROXY_NETWORK in _networks(private):
            errors.append(f"{PRIVATE} must not join the {PROXY_NETWORK} network")
        for host_ip, published in _published(private):
            if host_ip != "127.0.0.1":
                errors.append(f"{PRIVATE} must publish port {published} on 127.0.0.1 only")
    return errors


def _load(path: str) -> dict:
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
    parser = argparse.ArgumentParser(prog="check_deploy", description=__doc__.splitlines()[0])
    parser.add_argument("compose_file", nargs="?", default="docker-compose.example.yml")
    parser.add_argument("--stage", choices=STAGES, default="public")
    args = parser.parse_args(argv)
    errors = check(_load(args.compose_file), args.stage)
    for item in errors:
        print(f"FAIL: {item}", file=sys.stderr)
    if not errors:
        print(f"ok: stage {args.stage}")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
