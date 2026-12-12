"""User-facing HTML for login denial and consent. No JavaScript at all.

Copied from the knowledge-base backend (ADR 006). The consent page lists
backends and their scopes from the gateway configuration (ADR 002), not tools.
"""

from __future__ import annotations

import html
from urllib.parse import urlparse

from starlette.responses import HTMLResponse, Response

from .scopes import ACCESS_LABELS, ScopeInfo

_DEFAULT_PORTS = {"http": 80, "https": 443}
_HTTP_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_CSP_UNSAFE = frozenset(" \t\r\n;,'\"\\")


def safe_form_action_origin(redirect_uri: str) -> str | None:
    """Return a CSP origin for form-action, or None if the URI is not safe.

    Only https, or http with a loopback host (localhost, 127.0.0.1 or [::1]; ADR 008),
    is accepted. The result is scheme, host and port (when not the default) — never
    path, query or fragment.
    """
    if not redirect_uri or any(ch in redirect_uri for ch in "\t\r\n"):
        return None
    try:
        parsed = urlparse(redirect_uri)
    except ValueError:
        return None
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if parsed.username is not None or parsed.password is not None:
        return None
    if not host or scheme not in _DEFAULT_PORTS:
        return None
    if scheme == "http" and host not in _HTTP_HOSTS:
        return None
    try:
        host.encode("ascii")
        port = parsed.port
    except (UnicodeEncodeError, ValueError):
        return None
    if port == 0:
        return None
    host_part = f"[{host}]" if ":" in host else host
    if port is not None and port != _DEFAULT_PORTS[scheme]:
        origin = f"{scheme}://{host_part}:{port}"
    else:
        origin = f"{scheme}://{host_part}"
    if any(ch in origin for ch in _CSP_UNSAFE):
        return None
    return origin


def _auth_csp(form_action_origin: str | None = None) -> str:
    form_action = "form-action 'self'"
    if form_action_origin:
        form_action = f"form-action 'self' {form_action_origin}"
    return (
        "default-src 'none'; style-src 'unsafe-inline'; "
        f"{form_action}; frame-ancestors 'none'; base-uri 'none'"
    )


AUTH_PAGE_HEADERS = {
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": _auth_csp(),
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}


def apply_auth_headers(
    response: Response, *, form_action_origin: str | None = None
) -> Response:
    """Attach the anti-clickjacking and cache headers used on every auth page."""
    for name, value in AUTH_PAGE_HEADERS.items():
        response.headers[name] = value
    if form_action_origin is not None:
        response.headers["Content-Security-Policy"] = _auth_csp(form_action_origin)
    return response


def html_auth_response(
    content: str,
    status_code: int = 200,
    *,
    form_action_origin: str | None = None,
) -> HTMLResponse:
    return apply_auth_headers(
        HTMLResponse(content, status_code=status_code),
        form_action_origin=form_action_origin,
    )


DENIED_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Access denied</title>
  <style>
    body { font-family: system-ui, sans-serif; margin: 2rem; color: #1a1a1a; }
  </style>
</head>
<body>
  <h1>Access denied</h1>
  <p>The sign-in could not be completed.</p>
</body>
</html>
"""


def denied_page() -> str:
    return DENIED_HTML


def _scope_label(info: ScopeInfo) -> str:
    access = ACCESS_LABELS.get(info.access, info.access)
    area = f"{info.area}: " if info.area else ""
    return f"{html.escape(area)}{html.escape(access)} <code>{html.escape(info.scope)}</code>"


def consent_page(
    *,
    action: str,
    csrf: str,
    scopes_by_backend: dict[str, list[ScopeInfo]],
    client_name: str,
    redirect_host: str,
) -> str:
    # Every box starts unchecked, write scopes included (ADR 002: no default grant).
    sections = []
    for backend, infos in scopes_by_backend.items():
        boxes = "\n        ".join(
            f'<label><input type="checkbox" name="scope" value="{html.escape(i.scope, quote=True)}"> '
            f"{_scope_label(i)}</label>"
            for i in infos
        )
        sections.append(
            f"<fieldset>\n        <legend>Backend: {html.escape(backend)}</legend>\n        {boxes}\n      </fieldset>"
        )
    fields = "\n      ".join(sections) or "<p>No scope was requested.</p>"
    action_esc = html.escape(action, quote=True)
    csrf_esc = html.escape(csrf, quote=True)
    client_esc = html.escape(client_name)
    host_esc = html.escape(redirect_host)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Grant access</title>
  <style>
    body {{ font-family: system-ui, sans-serif; margin: 2rem; color: #1a1a1a; max-width: 36rem; }}
    fieldset {{ margin: 1rem 0; }}
    label {{ display: block; margin: 0.5rem 0; }}
    button {{ margin-top: 1rem; }}
  </style>
</head>
<body>
  <h1>Grant access</h1>
  <p>Client: {client_esc}</p>
  <p>Returns to: {host_esc}</p>
  <p>Tick what this client may use through the gateway. Nothing is granted by default.
  A write scope also needs the read scope of the same area.</p>
  <form method="post" action="{action_esc}">
    <input type="hidden" name="csrf" value="{csrf_esc}">
      {fields}
    <button type="submit">Grant</button>
  </form>
</body>
</html>
"""
