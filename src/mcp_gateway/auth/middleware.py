"""Adapters in front of the SDK's OAuth endpoints: body limit, client authentication, rate limit.

Copied from the knowledge-base backend (ADR 006) and hardened after review:

- `/token` and `/revoke` read at most `MAX_FORM_BYTES` of an urlencoded body.
- The client may authenticate with `client_secret_post` or `client_secret_basic`
  (RFC 6749 §2.3.1), as the authorization server metadata advertises. Both
  are turned into the post form, with the secret replaced by its digest, so
  the database never holds or compares the raw secret.
- The rate limit keys `/token` and `/revoke` by the client id only when the
  request carries that client's right secret, so a flood that knows the client
  id (it is not a secret) but not the secret cannot exhaust the owner's refresh.
  Anonymous routes are keyed by the client address (the real one behind the
  proxy when `--forwarded-allow-ips` is set).
- For a client that enabled loopback redirect URIs (ADR 008), `/authorize` and
  `/token` check the raw `redirect_uri` before the SDK parses and rewrites it.
"""

from __future__ import annotations

import base64
import binascii
import json
import time
from collections import defaultdict, deque
from collections.abc import Callable
from urllib.parse import parse_qsl, unquote, urlencode

from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from . import logging as authlog
from .loopback import is_loopback_redirect
from .security import digest
from .store import ClientRow

CLIENT_AUTH_PATHS = ("/token", "/revoke")
REDIRECT_PATHS = ("/authorize", "/token")
LIMITED_PATHS = ("/authorize", "/token", "/revoke", "/oauth/github/callback", "/oauth/consent")
WINDOW_SECONDS = 60
MAX_REQUESTS = 60
MAX_FORM_BYTES = 16 * 1024
FORM_TYPE = "application/x-www-form-urlencoded"


class _Refused(Exception):
    def __init__(self, status: int, error: str):
        self.status = status
        self.error = error


async def _respond(send: Send, status: int, error: str, extra: list[tuple[bytes, bytes]] | None = None) -> None:
    body = json.dumps({"error": error}).encode()
    await send({
        "type": "http.response.start",
        "status": status,
        "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
                    (b"cache-control", b"no-store"), *(extra or [])],
    })
    await send({"type": "http.response.body", "body": body})


def _header(scope: Scope, name: bytes) -> str | None:
    for key, value in scope.get("headers") or []:
        if key.lower() == name:
            return value.decode("latin-1")
    return None


async def read_form_body(scope: Scope, receive: Receive) -> bytes:
    """The whole body, refused above MAX_FORM_BYTES (declared or streamed)."""
    declared = _header(scope, b"content-length")
    if declared is not None:
        try:
            if int(declared) > MAX_FORM_BYTES:
                raise _Refused(413, "invalid_request")
        except ValueError:
            raise _Refused(400, "invalid_request") from None
    chunks: list[bytes] = []
    size = 0
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            raise _Refused(400, "invalid_request")
        chunk = message.get("body", b"")
        size += len(chunk)
        if size > MAX_FORM_BYTES:
            raise _Refused(413, "invalid_request")
        chunks.append(chunk)
        if not message.get("more_body", False):
            return b"".join(chunks)


def _replay(body: bytes) -> Receive:
    sent = False

    async def receive() -> Message:
        nonlocal sent
        if sent:
            return {"type": "http.request", "body": b"", "more_body": False}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return receive


def _basic_credentials(scope: Scope) -> tuple[str, str] | None:
    """(client_id, secret) from an `Authorization: Basic` header, or None. Malformed raises."""
    auth = _header(scope, b"authorization")
    if not auth or not auth.lower().startswith("basic "):
        return None
    try:
        decoded = base64.b64decode(auth[6:].strip().encode("ascii"), validate=True).decode("utf-8")
        client_id, secret = decoded.split(":", 1)
    except (ValueError, UnicodeDecodeError, binascii.Error):
        raise _Refused(401, "invalid_client") from None
    return unquote(client_id), unquote(secret)


def form_client_credentials(scope: Scope, body: bytes) -> tuple[str, str] | None:
    """(client_id, secret) from Basic or the post form, or None when either is missing or malformed."""
    try:
        basic = _basic_credentials(scope)
    except _Refused:
        return None
    if basic:
        return basic
    try:
        fields = dict(parse_qsl(body.decode("utf-8"), keep_blank_values=True))
    except UnicodeDecodeError:
        return None
    client_id, secret = fields.get("client_id"), fields.get("client_secret")
    return (client_id, secret) if client_id and secret else None


class ClientSecretDigestMiddleware:
    """Normalize client authentication on /token and /revoke, and hash the secret.

    The SDK compares `client_secret` in constant time against `get_client()`,
    which returns the stored digest. Basic credentials move into the form (the
    client is registered for `client_secret_post`), so both methods work.
    """

    def __init__(self, app: ASGIApp, pepper: str) -> None:
        self.app = app
        self.pepper = pepper

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("path") not in CLIENT_AUTH_PATHS or scope.get("method") != "POST":
            await self.app(scope, receive, send)
            return
        try:
            content_type = (_header(scope, b"content-type") or "").split(";")[0].strip().lower()
            if content_type != FORM_TYPE:
                raise _Refused(400, "invalid_request")
            body = await read_form_body(scope, receive)
            items = parse_qsl(body.decode("utf-8"), keep_blank_values=True)
            basic = _basic_credentials(scope)
            if basic:
                basic_id, basic_secret = basic
                form_ids = {v for k, v in items if k == "client_id"}
                if form_ids - {basic_id} or any(k == "client_secret" for k, _ in items):
                    raise _Refused(401, "invalid_client")  # one client, one method
                items = [(k, v) for k, v in items if k != "client_id"]
                items += [("client_id", basic_id), ("client_secret", basic_secret)]
        except UnicodeDecodeError:
            await _respond(send, 400, "invalid_request")
            return
        except _Refused as refused:
            await _respond(send, refused.status, refused.error)
            return
        items = [(k, digest(self.pepper, v) if k == "client_secret" else v) for k, v in items]
        new_body = urlencode(items).encode("ascii")
        headers = [(k, v) for k, v in scope["headers"]
                   if k.lower() not in (b"authorization", b"content-length", b"content-type")]
        headers += [(b"content-type", FORM_TYPE.encode()), (b"content-length", str(len(new_body)).encode())]
        await self.app({**scope, "headers": headers}, _replay(new_body), send)


class LoopbackRedirectMiddleware:
    """Check the raw `redirect_uri` of a loopback-enabled client on /authorize and /token (ADR 008).

    The SDK parses `redirect_uri` into a URL that rewrites spellings such as
    `127.1` or `LOCALHOST`, so the loopback rule runs here, on the value as
    sent. A request that names a loopback-enabled client must carry one
    `client_id` and at most one `redirect_uri`, either exactly one of the
    client's registered URIs or a loopback URI with its path; anything else is
    refused with 400 and no redirect. Requests for other clients pass
    untouched, so they keep the SDK's exact match. Placed inside
    ClientSecretDigestMiddleware, so `/token` already has `client_id` in the form.
    """

    def __init__(self, app: ASGIApp, get_client: Callable[[str], ClientRow | None]) -> None:
        self.app = app
        self.get_client = get_client

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path")
        method = scope.get("method")
        # /authorize: the SDK reads the query on GET and the form on any other method
        # (Starlette also routes HEAD there), so every method is checked the same way.
        if scope["type"] != "http" or path not in REDIRECT_PATHS or (path == "/token" and method != "POST"):
            await self.app(scope, receive, send)
            return
        if method == "GET":
            # The same parsing as Starlette's query_params, which the SDK reads.
            items: list[tuple[str, object]] = list(
                parse_qsl(scope.get("query_string", b"").decode("latin-1"), keep_blank_values=True)
            )
        else:
            try:
                body = await read_form_body(scope, receive)
            except _Refused as refused:
                await _respond(send, refused.status, refused.error)
                return
            receive = _replay(body)
            form = await Request(scope, _replay(body)).form()
            items = list(form.multi_items())
            await form.close()
        client_ids = [value for key, value in items if key == "client_id"]
        rows = [self.get_client(value) for value in client_ids if isinstance(value, str)]
        flagged = [row for row in rows if row is not None and row.allow_loopback]
        if flagged and not _redirect_allowed(flagged[0], client_ids, items):
            if path == "/authorize":
                authlog.event(authlog.AUTHORIZE_DENIED, "invalid_request")
            await _respond(send, 400, "invalid_request")
            return
        await self.app(scope, receive, send)


def _redirect_allowed(row: ClientRow, client_ids: list[object], items: list[tuple[str, object]]) -> bool:
    if len(client_ids) != 1:
        return False
    uris = [value for key, value in items if key == "redirect_uri"]
    if not uris:
        return True  # the SDK falls back to the single registered URI, as for every client
    if len(uris) > 1 or not isinstance(uris[0], str):  # a file part is never a URI
        return False
    return uris[0] in row.redirect_uris or is_loopback_redirect(uris[0], row.loopback_path)


class RateLimitMiddleware:
    """In-process sliding-window limit on the OAuth endpoints and the login pages.

    `/token` and `/revoke` are keyed by the client id when `is_authentic_client`
    accepts its id and secret; every other request shares one bucket, so it
    cannot reach the registered client's. Other routes are keyed by the client
    address.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        is_authentic_client: Callable[[str, str], bool] | None = None,
        max_requests: int = MAX_REQUESTS,
        window_seconds: int = WINDOW_SECONDS,
    ) -> None:
        self.app = app
        self.is_authentic_client = is_authentic_client or (lambda _client_id, _secret: False)
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._hits: dict[tuple[str, str], deque[float]] = defaultdict(deque)

    def _allow(self, key: tuple[str, str]) -> bool:
        now = time.monotonic()
        cutoff = now - self.window_seconds
        bucket = self._hits[key]
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        if len(bucket) >= self.max_requests:
            return False
        bucket.append(now)
        # Drop idle buckets so addresses that come and go do not accumulate.
        if len(self._hits) > 1024:
            for stale in [k for k, b in self._hits.items() if not b or b[-1] < cutoff]:
                del self._hits[stale]
        return True

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path") or ""
        if scope["type"] != "http" or path not in LIMITED_PATHS:
            await self.app(scope, receive, send)
            return
        if path in CLIENT_AUTH_PATHS and scope.get("method") == "POST":
            try:
                body = await read_form_body(scope, receive)
            except _Refused as refused:
                await _respond(send, refused.status, refused.error)
                return
            credentials = form_client_credentials(scope, body)
            authentic = credentials is not None and self.is_authentic_client(*credentials)
            key = (f"client:{credentials[0]}" if authentic else "client:unauthenticated", path)
            receive = _replay(body)
        else:
            key = ((scope.get("client") or ("unknown", 0))[0], path)
        if not self._allow(key):
            await _respond(send, 429, "temporarily_unavailable", [(b"retry-after", str(self.window_seconds).encode())])
            return
        await self.app(scope, receive, send)
