"""Auth logs: event names and outcomes only (ADR 003, ADR 006).

Never tokens, codes, `state` values, client ids, secrets or GitHub responses.
"""

from __future__ import annotations

import logging
import sys
from datetime import UTC, datetime
from typing import TextIO

LOGGER_NAME = "mcp_gateway.auth"
logger = logging.getLogger(LOGGER_NAME)

LOGIN_DENIED = "auth.login.denied"
LOGIN_OK = "auth.login.ok"
TOKEN_REFRESHED = "auth.token.refreshed"
REFRESH_REUSE_REVOKED = "auth.refresh.reuse_revoked"
CLIENT_UNKNOWN = "auth.client.unknown"
TOKEN_REVOKED = "auth.token.revoked"
CODE_REUSE_REVOKED = "auth.code.reuse_revoked"
AUTHORIZE_DENIED = "auth.authorize.denied"
AUTHORIZE_SCOPE_NARROWED = "auth.authorize.scope_narrowed"
GATEWAY_START = "gateway.start"

_FORMATTER_MARK = "_mcp_gateway_auth_events"


class AuthEventFormatter(logging.Formatter):
    """One line: '<UTC ISO-8601> <event> <result>'. Nothing else."""

    def format(self, record: logging.LogRecord) -> str:
        stamp = datetime.fromtimestamp(record.created, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        return f"{stamp} {record.getMessage()}"


def configure_auth_logging(*, stream: TextIO | None = None) -> None:
    """Emit auth events at INFO to stderr. Call once, in OAuth mode.

    propagate is False so these lines do not go through the root logger.
    """
    log = logging.getLogger(LOGGER_NAME)
    log.disabled = False
    log.setLevel(logging.INFO)
    log.propagate = False
    target = sys.stderr if stream is None else stream
    if stream is None:
        for handler in log.handlers:
            if getattr(handler, _FORMATTER_MARK, False):
                return
    handler = logging.StreamHandler(target)
    handler.setLevel(logging.INFO)
    handler.setFormatter(AuthEventFormatter())
    setattr(handler, _FORMATTER_MARK, True)
    log.addHandler(handler)


def event(name: str, result: str = "ok") -> None:
    """Log an auth event without tokens, codes, state, secrets or GitHub payloads."""
    logger.info("%s %s", name, result)
