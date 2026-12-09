"""Shared fixtures: fictional keys, free ports and real processes for end-to-end tests."""

from __future__ import annotations

import os
import secrets
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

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

[backends.training.public_names]
{public_names}

[clients.local-dev]
scopes = ["training:read"]
tools = ["training_session_summary", "training_exercise_progression", "training_constraints",
         "training_cycle_state"]
prompts = ["training_weekly_review"]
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


def run_gateway(tmp_path: Path, config: str, key: str | None, *extra_args: str, name: str = "gateway",
                env_extra: dict[str, str] | None = None) -> tuple[Proc, int]:
    port = free_port()
    config_path = tmp_path / f"{name}.toml"
    config_path.write_text(config, "utf-8")
    env = base_env(**({"GATEWAY_KEY_TRAINING": key} if key is not None else {}), **(env_extra or {}))
    args = [sys.executable, "-m", "mcp_gateway", "--config", str(config_path), "--port", str(port), *extra_args]
    return Proc(args, env, tmp_path, name), port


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
