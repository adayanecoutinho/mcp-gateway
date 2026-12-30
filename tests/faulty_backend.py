"""A loopback server between the gateway and the fictional backend that can answer badly.

Without a fault it forwards each request to the real fictional backend. With
one, it answers the chosen JSON-RPC method itself. For a redirect it can let the
backend do the work first, as a service that writes and then answers 307. It
records every request, so a test can count how often the gateway sent one.
"""

from __future__ import annotations

import http.client
import json
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOP_HEADERS = {"host", "connection", "content-length", "transfer-encoding", "accept-encoding"}
READ_ONLY = "session_summary"  # the only tool this server declares read-only


@dataclass
class Fault:
    status: int = 200
    body: bytes = b""  # REQUEST_ID in it becomes the id of the request being answered
    headers: dict[str, str] = field(default_factory=dict)
    after_backend: bool = False  # the backend runs the request before this answer
    only_path: str | None = None  # other paths get a normal answer
    drop: bool = False  # close the connection without an answer
    together: threading.Barrier | None = None  # wait until this many requests are being answered


@dataclass(frozen=True)
class Seen:
    path: str
    verb: str
    method: str | None
    name: str | None


class FaultyBackend:
    def __init__(self, backend_port: int, *, legacy: bool = False):
        self.backend_port = backend_port
        self.legacy = legacy
        self.faults: dict[str, Fault] = {}
        self.seen: list[Seen] = []
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self._server.daemon_threads = True
        self.port = self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def reset(self) -> None:
        self.faults.clear()
        self.seen.clear()

    def sent(self, method: str) -> list[Seen]:
        return [seen for seen in self.seen if seen.method == method]

    def forward(self, path: str, body: bytes, headers: dict[str, str]) -> tuple[int, dict[str, str], bytes]:
        path = "/mcp" if path == "/moved" else path  # a redirect that was followed would work
        connection = http.client.HTTPConnection("127.0.0.1", self.backend_port, timeout=20)
        try:
            connection.request("POST", path, body, headers)
            response = connection.getresponse()
            kept = {name: response.headers[name] for name in ("Content-Type", "Location") if name in response.headers}
            return response.status, kept, response.read()
        finally:
            connection.close()

    def _handler(self) -> Callable[..., BaseHTTPRequestHandler]:
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args) -> None:
                pass

            def answer(self, status: int, headers: dict[str, str], body: bytes) -> None:
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                owner.seen.append(Seen(self.path, "GET", None, None))
                fault = owner.faults.get("GET")
                if fault:
                    self.answer(fault.status, fault.headers, fault.body)
                else:
                    self.answer(405, {}, b"")

            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                message = json.loads(body)
                method, params = message.get("method"), message.get("params") or {}
                owner.seen.append(Seen(self.path, "POST", method, params.get("name") or params.get("uri")))
                headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP_HEADERS}
                fault = owner.faults.get(method)
                if fault and fault.only_path not in (None, self.path):
                    fault = None
                if fault:
                    if fault.after_backend:
                        owner.forward(self.path, body, headers)
                    if fault.together:
                        fault.together.wait(20)
                    if fault.drop:
                        self.close_connection = True
                        return
                    answer = fault.body.replace(b"REQUEST_ID", json.dumps(message.get("id")).encode())
                    self.answer(fault.status, fault.headers, answer)
                    return
                if owner.legacy and method == "server/discover":
                    self.answer(404, {}, b"")
                    return
                status, kept, answer = owner.forward(self.path, body, headers)
                if method == "tools/list" and kept.get("Content-Type", "").startswith("application/json"):
                    listed = json.loads(answer)
                    for tool in listed.get("result", {}).get("tools", []):
                        if tool["name"] == READ_ONLY:
                            tool["annotations"] = {"readOnlyHint": True}
                    answer = json.dumps(listed).encode()
                self.answer(status, kept, answer)

        return Handler
