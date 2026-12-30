"""Shared fixtures: fictional keys, free ports and real processes for end-to-end tests."""

from __future__ import annotations

import os
import re
import secrets
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path

import pytest
from mcp import Client

ROOT = Path(__file__).resolve().parent.parent
BACKEND_SCRIPT = ROOT / "examples" / "fictional_backend" / "server.py"
sys.path.insert(0, str(ROOT / "examples" / "fictional_backend"))


@pytest.fixture
def anyio_backend():
    return "asyncio"


def new_key() -> str:
    """A fresh fictional key, generated at test time; nothing is stored in the repository."""
    return secrets.token_urlsafe(32)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


# Shown while the fictional backend is down (ADR 011).
NOTICE = (
    "Fictional training data is unavailable or did not answer. Do not assume that there is no restriction. "
    "Call training_constraints the next time training comes up, not in this answer. This notice ends when that "
    "tool answers without an error, but a notice inside that answer still holds."
)


def config_text(backend_port: int, *, tools_extra: str = "", public_names: str = "") -> str:
    return f"""
[gateway]
instructions_limit = 8000

[backends.training]
url = "http://127.0.0.1:{backend_port}/mcp"
prefix = "training"
key_env = "GATEWAY_KEY_TRAINING"
scopes = ["training:read", "training:write"]
tool_scope = "training:read"
timeout_seconds = 20
tools = ["session_summary", "exercise_progression", "training_constraints", "cycle_state",
         "weekly_cardio"{tools_extra}]
prompts = ["weekly_review"]
resource_schemes = ["notes"]

[backends.training.unavailable]
tool = "training_constraints"
notice = "{NOTICE}"

[backends.training.public_names]
{public_names}

[clients.local-dev]
scopes = ["training:read"]
tools = ["training_session_summary", "training_exercise_progression", "training_constraints",
         "training_cycle_state"]
prompts = ["training_weekly_review"]
"""


# A second backend for a configuration, before its clients. PORT is replaced by the test.
OTHER = """
[backends.other]
url = "http://127.0.0.1:PORT/mcp"
prefix = "other"
key_env = "GATEWAY_KEY_OTHER"
scopes = ["other:read"]
tool_scope = "other:read"
tools = ["search"]
resource_schemes = ["other"]

[backends.other.unavailable]
tool = "search"
notice = "The other fictional backend is unavailable."

"""


class Proc:
    def __init__(self, args: list[str], env: dict[str, str], logdir: Path, name: str):
        self.out_path = logdir / f"{name}.out"
        self.err_path = logdir / f"{name}.err"
        self._out = open(self.out_path, "wb")
        self._err = open(self.err_path, "wb")
        self.popen = subprocess.Popen(args, env=env, stdout=self._out, stderr=self._err, cwd=ROOT)

    def output(self) -> str:
        self._out.flush()
        self._err.flush()
        return self.out_path.read_text("utf-8", "replace") + self.err_path.read_text("utf-8", "replace")

    def stdout(self) -> str:
        self._out.flush()
        return self.out_path.read_text("utf-8", "replace")

    def stop(self) -> None:
        if self.popen.poll() is None:
            self.popen.terminate()
            try:
                self.popen.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.popen.kill()
        self._out.close()
        self._err.close()


def base_env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("GATEWAY_", "EXAMPLE_BACKEND_KEY", "GITHUB_", "ALLOWED_GITHUB_"))}
    env["PYTHONUNBUFFERED"] = "1"
    env.update(extra)
    return env


def wait_for_port(port: int, proc: Proc, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.popen.poll() is not None:
            raise RuntimeError(f"process exited early:\n{proc.output()}")
        with socket.socket() as sock:
            if sock.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(0.2)
    raise RuntimeError(f"port {port} not ready:\n{proc.output()}")


def wait_for_health(port: int, proc: Proc, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.popen.poll() is not None:
            raise RuntimeError(f"gateway exited early:\n{proc.output()}")
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as response:
                if response.status == 200:
                    return
        except OSError:
            pass
        time.sleep(0.2)
    raise RuntimeError(f"gateway not healthy:\n{proc.output()}")


def start_backend(tmp_path: Path, key: str) -> tuple[Proc, int]:
    port = free_port()
    proc = Proc([sys.executable, str(BACKEND_SCRIPT), "--port", str(port)],
                base_env(EXAMPLE_BACKEND_KEY=key), tmp_path, "backend")
    wait_for_port(port, proc)
    return proc, port


# Runs the gateway with other times between its checks of the backends: active, after a failure, stuck.
WITH_TIMES = """
import sys
try:
    import mcp_gateway.services as services
    services.ACTIVE_SECONDS, services.RETRY_SECONDS, services.STALE_SECONDS = TIMES
except ImportError:
    pass  # a gateway without these checks runs as it is
PATCH
from mcp_gateway.cli import main
sys.exit(main(sys.argv[1:]))
"""
NO_CHECKS = (3600.0, 3600.0, 7200.0)  # a test that counts requests or lines sees no background check


def run_gateway(tmp_path: Path, config: str, key: str | None, *extra_args: str, name: str = "gateway",
                env_extra: dict[str, str] | None = None,
                times: tuple[float, float, float] | None = None, patch: str = "") -> tuple[Proc, int]:
    port = free_port()
    config_path = tmp_path / f"{name}.toml"
    config_path.write_text(config, "utf-8")
    env = base_env(**({"GATEWAY_KEY_TRAINING": key} if key is not None else {}), **(env_extra or {}))
    start = ["-c", WITH_TIMES.replace("TIMES", str(times)).replace("PATCH", patch)] if times else ["-m", "mcp_gateway"]
    args = [sys.executable, *start, "--config", str(config_path), "--port", str(port), *extra_args]
    return Proc(args, env, tmp_path, name), port


def services_health(port: int, token: str | None = None) -> tuple[int, str]:
    """Status and body of /health/services."""
    request = urllib.request.Request(f"http://127.0.0.1:{port}/health/services",
                                     headers={"Authorization": f"Bearer {token}"} if token else {})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as refused:
        return refused.code, refused.read().decode()


def wait_until(ready: Callable[[], object], timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while not ready():
        assert time.monotonic() < deadline, "the expected change did not come"
        time.sleep(0.05)


QUICK_CHECKS = (0.3, 0.3, 60.0)

# On Windows, asyncio itself writes this when the other side has already reset a connection that it closes.
WINDOWS_RESET = re.compile(r"^\S+ ERROR asyncio base_events\.default_exception_handler:\d+ error=ConnectionResetError.*\n"
                           r"  error ConnectionResetError.*\n    at asyncio\.events\._run:\d+\n"
                           r"    at asyncio\.proactor_events\._call_connection_lost:\d+\n", re.M)


def written(proc: Proc) -> str:
    """What the gateway wrote on stderr, without that line of the platform."""
    return WINDOWS_RESET.sub("", proc.err_path.read_text("utf-8", "replace"))


async def assert_only_the_notice(proc: Proc, port: int, backend, state: str, reason: str) -> str:
    """The training backend is `state` since the start, for `reason`, and nothing else stopped.

    `backend` is the `FaultyBackend` in front of it. Returns all that the gateway
    showed, to clients and in the log, after at least one repeated check. The checks
    that repeat the same failure write nothing on stderr, not only no state line.
    """
    wait_for_health(port, proc)
    at_start = len(backend.sent("server/discover"))
    # One more than two rounds: the second round, which is a repeated check, is over.
    wait_until(lambda: len(backend.sent("server/discover")) > 2 * at_start)
    logged, checked = written(proc), len(backend.sent("server/discover"))
    async with Client(f"http://127.0.0.1:{port}/mcp", mode="auto") as client:
        shown = [client.instructions]
        assert NOTICE in client.instructions
        listed = (await client.list_tools()).tools
        assert [tool.name for tool in listed] == ["training_constraints"] and listed[0].description == NOTICE
        assert (await client.list_resources()).resources == [] and (await client.list_prompts()).prompts == []
        for name in ("training_session_summary", "training_constraints"):
            result = await client.call_tool(name, {})
            message, detail = (block.text for block in result.content)
            assert result.is_error and message.startswith("Serviço indisponível. Nada foi enviado. (request ")
            assert detail == f"Backend: training\n\n{NOTICE}"
            shown += [message, detail]
    assert backend.sent("tools/call") == []
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as response:
        assert response.status == 200
    status, body = services_health(port)
    assert (status, body) == (503, '{"status":"degraded","affected":1}')
    # Two more rounds: at least one whole check began and ended after `logged` was read.
    wait_until(lambda: len(backend.sent("server/discover")) > checked + 2 * at_start)
    assert written(proc) == logged
    log = proc.output()
    lines = re.findall(r"^\S+ WARNING mcp_gateway backend is .*$", log, re.M)
    assert len(lines) == 1, log
    # The failure itself was told once: the lines about this backend come from one check only.
    assert len(set(re.findall(r"backend=training request=([0-9a-f]{32})", proc.err_path.read_text("utf-8")))) == 1, log
    assert re.search(rf"backend is {state}: {reason} backend=training request=[0-9a-f]{{32}}( status=\d+)?$", lines[0]), log
    return "\n".join([*shown, *(tool.model_dump_json() for tool in listed), body, log])


DEV_ARGS = ("--insecure-dev-no-auth", "--dev-client", "local-dev")


@pytest.fixture
def stack(tmp_path):
    """Fictional backend plus gateway, both real processes on loopback ports."""
    key = new_key()
    backend, backend_port = start_backend(tmp_path, key)
    gateway, gateway_port = run_gateway(tmp_path, config_text(backend_port), key, *DEV_ARGS)
    try:
        wait_for_health(gateway_port, gateway)
        yield {"backend": backend, "gateway": gateway, "url": f"http://127.0.0.1:{gateway_port}/mcp",
               "backend_port": backend_port, "key": key}
    finally:
        gateway.stop()
        backend.stop()
