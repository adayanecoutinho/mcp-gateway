"""Audit log: one JSON line per MCP request, never content (ADR 003).

Fields: ts, event, client_id, backend, method, tool, outcome, duration_ms,
request_id. Arguments, results, resource URIs, prompt arguments, tokens and
assertions are never passed to this module, so they cannot be logged.
"""

from __future__ import annotations

import json
import logging
import sys
from datetime import UTC, datetime

LOGGER_NAME = "mcp_gateway.audit"
OUTCOMES = {"ok", "denied", "backend_error", "timeout"}

_logger = logging.getLogger(LOGGER_NAME)


def configure(stream=None) -> None:
    """Send audit lines to stdout at WARNING, without other handlers' formatting."""
    if any(getattr(h, "_mcp_gateway_audit", False) for h in _logger.handlers):
        return
    handler = logging.StreamHandler(stream or sys.stdout)
    handler.setFormatter(logging.Formatter("%(message)s"))
    handler._mcp_gateway_audit = True  # type: ignore[attr-defined]
    _logger.addHandler(handler)
    _logger.setLevel(logging.WARNING)
    _logger.propagate = False


def record(
    *,
    event: str,
    client_id: str,
    backend: str | None,
    method: str,
    tool: str | None,
    outcome: str,
    duration_ms: int,
    request_id: str,
) -> dict:
    if outcome not in OUTCOMES:
        raise ValueError(f"unknown audit outcome {outcome!r}")
    line = {
        "ts": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "event": event,
        "client_id": client_id,
        "backend": backend,
        "method": method,
        "tool": tool,
        "outcome": outcome,
        "duration_ms": duration_ms,
        "request_id": request_id,
    }
    _logger.warning(json.dumps(line, separators=(",", ":")))
    return line
