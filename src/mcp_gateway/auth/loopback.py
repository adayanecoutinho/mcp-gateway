"""Loopback redirect URIs for local agents (ADR 008, RFC 8252 §7.3).

Off by default and enabled per client. When a client has a loopback path, a
redirect URI is accepted beyond its registered ones only if the raw string is

    http://{127.0.0.1 | localhost | [::1]}[:port]<path>

with the exact host spelling, a port from 1 to 65535 without leading zeros
(80, the default, only as no port) or no port, and a path equal to the client's loopback path: no userinfo, query,
fragment, percent-encoding or dot segment. The check runs on the raw request
value, because the SDK's URL parsing rewrites spellings such as `127.1`.
"""

from __future__ import annotations

import re

LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "[::1]")
_LOOPBACK_URI = re.compile(
    r"http://(?P<host>127\.0\.0\.1|localhost|\[::1\])(?::(?P<port>[1-9][0-9]{0,4}))?(?P<path>/[^?#]*)\Z"
)
# A registered path: absolute, plain ASCII segments; no empty, dot-led or encoded segment.
_PATH = re.compile(r"(?:/[A-Za-z0-9_~-][A-Za-z0-9._~-]*)+\Z")


def valid_loopback_path(path: str) -> bool:
    """A path an operator may register, such as `/callback`."""
    return isinstance(path, str) and _PATH.match(path) is not None


def is_loopback_redirect(uri: str, loopback_path: str | None) -> bool:
    """True when `uri` is a loopback redirect URI for a client whose loopback path is `loopback_path`."""
    if not loopback_path or not isinstance(uri, str):
        return False
    match = _LOOPBACK_URI.match(uri)
    if match is None:
        return False
    port = match.group("port")
    # An explicit :80 would be stored without it, so the code would not be bound to the raw value.
    if port is not None and (int(port) > 65535 or int(port) == 80):
        return False
    return match.group("path") == loopback_path
