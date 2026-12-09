"""GitHub callback and consent routes, outside bearer auth (ADR 006).

Copied from the knowledge-base backend and adapted to the low-level SDK server:
they are plain Starlette routes passed to `streamable_http_app`.
"""

from __future__ import annotations

import hmac
from urllib.parse import urlparse

import httpx2
from mcp.server.auth.provider import construct_redirect_uri
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.routing import Route

from . import logging as authlog
from .config import GITHUB_CALLBACK_PATH
from .pages import apply_auth_headers, consent_page, denied_page, html_auth_response, safe_form_action_origin
from .provider import GatewayOAuthProvider
from .scopes import write_without_read
from .security import new_id

CONSENT_PATH = "/oauth/consent"


def denied_response() -> HTMLResponse:
    authlog.event(authlog.LOGIN_DENIED, "denied")
    return html_auth_response(denied_page(), status_code=403)


def auth_page_routes(provider: GatewayOAuthProvider) -> list[Route]:
    async def github_callback(request: Request) -> Response:
        state = request.query_params.get("state") or ""
        if not state:
            return denied_response()
        pending = provider.store.get_pending_by_state(state)
        if pending is None or not provider.store.is_pending_fresh(pending):
            return denied_response()
        if not provider.store.mark_state_used(state):
            return denied_response()
        if request.query_params.get("error"):
            return denied_response()
        code = request.query_params.get("code") or ""
        if not code:
            return denied_response()
        github_token = None
        try:
            # ADR 006: the same explicit callback as in the authorization request.
            github_token = await provider.github.exchange_code(
                code=code, redirect_uri=provider.config.github_callback_url
            )
            user_id = await provider.github.fetch_user_id(github_token)
        except (OSError, RuntimeError, ValueError, KeyError, TypeError, httpx2.HTTPError):
            return denied_response()
        finally:
            if github_token:
                await provider.github.revoke_token(github_token)
            github_token = None
            del github_token
        # Only the numeric id counts; the login name can be renamed and reclaimed.
        if user_id != provider.config.allowed_github_user_id:
            return denied_response()
        client = provider.client_row(pending.client_id)
        if client is None:
            return denied_response()
        csrf = new_id()
        provider.store.mark_github_ok(pending.id, csrf, subject=str(user_id))
        return html_auth_response(
            consent_page(
                action=f"{CONSENT_PATH}?request={pending.id}",
                csrf=csrf,
                scopes_by_backend=provider.scopes.by_backend(pending.scopes),
                client_name=client.profile,
                redirect_host=urlparse(pending.redirect_uri).hostname or "",
            ),
            form_action_origin=safe_form_action_origin(pending.redirect_uri),
        )

    async def consent(request: Request) -> Response:
        pending_id = request.query_params.get("request") or ""
        pending = provider.store.get_pending(pending_id)
        if (
            pending is None
            or not pending.github_ok
            or not provider.store.is_pending_fresh(pending)
            or not pending.consent_csrf
            or not pending.subject
        ):
            return denied_response()
        form = await request.form()
        csrf = str(form.get("csrf") or "")
        if not hmac.compare_digest(csrf, pending.consent_csrf):
            return denied_response()
        requested = set(pending.scopes)
        granted = list(dict.fromkeys(
            str(raw) for raw in form.getlist("scope") if str(raw) in requested and provider.scopes.is_known(str(raw))
        ))
        # No default grant, and a write scope needs its read scope (ADR 002).
        if not granted or write_without_read(granted):
            return denied_response()
        if not provider.store.claim_pending(pending.id):
            return denied_response()  # another consent post already used this request
        code = provider.issue_authorization_code(pending, granted, pending.subject)
        authlog.event(authlog.LOGIN_OK, "ok")
        redirect = construct_redirect_uri(pending.redirect_uri, code=code, state=pending.client_state)
        return apply_auth_headers(RedirectResponse(url=redirect, status_code=302))

    return [
        Route(GITHUB_CALLBACK_PATH, github_callback, methods=["GET"]),
        Route(CONSENT_PATH, consent, methods=["POST"]),
    ]
