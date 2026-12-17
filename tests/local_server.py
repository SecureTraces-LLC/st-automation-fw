"""Local HTTP server for unit, integration and browser tests."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SHOP_HTML = (
    "<!DOCTYPE html>\n"
    '<html lang="en">\n'
    '<head><meta charset="utf-8"><title>Shop</title></head>\n'
    "<body><main><h1>Shop Home</h1><p>Welcome to the shop.</p></main></body>\n"
    "</html>\n"
)

ADMIN_HTML = (
    "<!DOCTYPE html>\n"
    '<html lang="en">\n'
    '<head><meta charset="utf-8"><title>Admin</title></head>\n'
    "<body><main><h1>Admin Console</h1><p>Welcome to admin.</p></main></body>\n"
    "</html>\n"
)


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path == "/":
            self._send_html(SHOP_HTML)
        elif self.path == "/set-cookie":
            self._send_html(
                SHOP_HTML,
                extra_headers={"Set-Cookie": "shop_session=shop-only; Path=/"},
            )
        elif self.path in {"/admin", "/admin/"}:
            self._send_html(ADMIN_HTML)
        elif self.path in {"/api/health", "/health"}:
            self._send_json({"status": "ok", "path": self.path})
        else:
            self.send_response(HTTPStatus.NOT_FOUND)
            self.end_headers()

    def _send_html(self, body: str, extra_headers: dict[str, str] | None = None) -> None:
        encoded = body.encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.end_headers()
        self.wfile.write(encoded)

    def _send_json(self, payload: dict[str, object]) -> None:
        encoded = json.dumps(payload).encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, format: str, *args: object) -> None:
        del format, args


@dataclass(frozen=True)
class LocalServer:
    base_url: str

    @property
    def api_url(self) -> str:
        return f"{self.base_url}/api"


@contextmanager
def run_local_server() -> Iterator[LocalServer]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield LocalServer(base_url=f"http://127.0.0.1:{server.server_port}")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)
