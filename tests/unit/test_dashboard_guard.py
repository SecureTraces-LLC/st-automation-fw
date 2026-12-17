from __future__ import annotations

from typing import Any

import pytest
from starlette.types import Message, Receive, Scope, Send

from sta_fw.dashboard.guard import RequestGuard, validate_port
from tests.event_loop import run_on_own_thread

PORT = 8765


class _RecordingApp:
    def __init__(self, *, respond: bool = False) -> None:
        self.calls: list[Scope] = []
        self._respond = respond

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        self.calls.append(scope)
        if self._respond and scope["type"] == "http":
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"content-type", b"text/html")],
                }
            )
            await send({"type": "http.response.body", "body": b"ok"})


def _http_scope(
    method: str = "GET",
    headers: list[tuple[bytes, bytes]] | None = None,
    path: str = "/",
) -> Scope:
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": [] if headers is None else headers,
    }


def _ws_scope(
    headers: list[tuple[bytes, bytes]] | None = None,
    path: str = "/_nicegui_ws/socket.io/",
) -> Scope:
    return {
        "type": "websocket",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "scheme": "ws",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"EIO=4&transport=websocket",
        "headers": [] if headers is None else headers,
    }


def _run_guard(
    scope: Scope,
    port: int = PORT,
    *,
    respond: bool = False,
) -> tuple[bool, list[Message]]:
    inner = _RecordingApp(respond=respond)
    guard = RequestGuard(inner, port=port)
    sent: list[Message] = []

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Message) -> None:
        sent.append(message)

    run_on_own_thread(guard(scope, receive, send))
    return bool(inner.calls), sent


@pytest.mark.parametrize(
    "bad_port",
    [-1, 0, 80, 1023, 65536, True],
    ids=["negative", "zero", "http-80", "below-1024", "above-65535", "bool"],
)
def test_guard_rejects_invalid_ports(bad_port: int) -> None:
    with pytest.raises(ValueError, match="1024"):
        RequestGuard(_RecordingApp(), port=bad_port)


@pytest.mark.parametrize("good_port", [1024, 8765, 65535], ids=["min", "typical", "max"])
def test_validate_port_accepts_unprivileged_range(good_port: int) -> None:
    assert validate_port(good_port) == good_port


@pytest.mark.parametrize(
    ("method", "headers"),
    [
        (
            "GET",
            [(b"host", f"127.0.0.1:{PORT}".encode())],
        ),
        (
            "HEAD",
            [(b"host", f"localhost:{PORT}".encode())],
        ),
        (
            "OPTIONS",
            [(b"HOST", f"127.0.0.1:{PORT}".encode())],
        ),
        (
            "GET",
            [
                (b"Host", f"127.0.0.1:{PORT}".encode()),
                (b"Origin", f"http://127.0.0.1:{PORT}".encode()),
            ],
        ),
        (
            "POST",
            [
                (b"host", f"localhost:{PORT}".encode()),
                (b"origin", f"http://localhost:{PORT}".encode()),
            ],
        ),
        (
            "POST",
            [
                (b"HoSt", f"127.0.0.1:{PORT}".encode()),
                (b"OrIgIn", f"http://localhost:{PORT}".encode()),
            ],
        ),
        (
            "POST",
            [
                (b"host", f"LOCALHOST:{PORT}".encode()),
                (b"origin", f"HTTP://LocalHost:{PORT}".encode()),
            ],
        ),
        (
            "GET",
            [
                (b"host", f"127.0.0.1:{PORT}".encode()),
                (b"origin", f"HTTP://127.0.0.1:{PORT}".encode()),
            ],
        ),
        (
            "GET",
            [
                (b"host", f"127.0.0.1:{PORT}".encode()),
                (b"sec-fetch-site", b"same-origin"),
            ],
        ),
        (
            "GET",
            [
                (b"host", f"127.0.0.1:{PORT}".encode()),
                (b"Sec-Fetch-Site", b"none"),
            ],
        ),
    ],
    ids=[
        "get-no-origin-loopback",
        "head-no-origin-localhost",
        "options-no-origin-uppercase-header",
        "get-same-origin",
        "post-localhost-origin",
        "post-mixed-case-headers",
        "post-mixed-case-origin-value",
        "get-uppercase-scheme-origin-value",
        "sec-fetch-site-same-origin",
        "sec-fetch-site-none",
    ],
)
def test_http_allowed(method: str, headers: list[tuple[bytes, bytes]]) -> None:
    passed, sent = _run_guard(_http_scope(method=method, headers=headers))

    assert passed is True
    assert sent == []


def test_http_allowed_adds_frame_protection_headers() -> None:
    passed, sent = _run_guard(
        _http_scope(headers=[(b"host", f"127.0.0.1:{PORT}".encode())]),
        respond=True,
    )

    assert passed is True
    assert len(sent) == 2
    headers = {k.lower(): v for k, v in sent[0]["headers"]}
    assert headers[b"content-type"] == b"text/html"
    assert headers[b"content-security-policy"] == b"frame-ancestors 'none'"
    assert headers[b"x-frame-options"] == b"DENY"
    assert sent[1] == {"type": "http.response.body", "body": b"ok"}


@pytest.mark.parametrize(
    ("method", "headers"),
    [
        (
            "GET",
            [(b"host", b"evil.example:80")],
        ),
        (
            "GET",
            [(b"host", f"evil.example:{PORT}".encode())],
        ),
        (
            "GET",
            [(b"host", b"127.0.0.1:9999")],
        ),
        (
            "GET",
            [(b"host", b"127.0.0.1")],
        ),
        (
            "GET",
            [],
        ),
        (
            "GET",
            [
                (b"host", b"evil.example:80"),
                (b"host", f"127.0.0.1:{PORT}".encode()),
            ],
        ),
        (
            "GET",
            [
                (b"host", f"127.0.0.1:{PORT}".encode()),
                (b"origin", b"http://evil.example"),
            ],
        ),
        (
            "GET",
            [
                (b"host", f"127.0.0.1:{PORT}".encode()),
                (b"origin", f"https://127.0.0.1:{PORT}".encode()),
            ],
        ),
        (
            "GET",
            [
                (b"host", f"127.0.0.1:{PORT}".encode()),
                (b"origin", b"null"),
            ],
        ),
        (
            "POST",
            [(b"host", f"127.0.0.1:{PORT}".encode())],
        ),
        (
            "PUT",
            [(b"host", f"127.0.0.1:{PORT}".encode())],
        ),
        (
            "DELETE",
            [(b"host", f"localhost:{PORT}".encode())],
        ),
        (
            "POST",
            [
                (b"host", f"127.0.0.1:{PORT}".encode()),
                (b"origin", f"http://127.0.0.1:{PORT}".encode()),
                (b"origin", b"http://evil.example"),
            ],
        ),
        (
            "GET",
            [
                (b"host", f"127.0.0.1:{PORT}".encode()),
                (b"sec-fetch-site", b"cross-site"),
            ],
        ),
        (
            "GET",
            [
                (b"host", f"127.0.0.1:{PORT}".encode()),
                (b"sec-fetch-site", b"same-site"),
            ],
        ),
        (
            "GET",
            [
                (b"host", f"127.0.0.1:{PORT}".encode()),
                (b"sec-fetch-site", b"unknown"),
            ],
        ),
        (
            "GET",
            [
                (b"host", f"127.0.0.1:{PORT}".encode()),
                (b"sec-fetch-site", b"same-origin"),
                (b"sec-fetch-site", b"cross-site"),
            ],
        ),
    ],
    ids=[
        "foreign-host",
        "dns-rebinding-host",
        "wrong-port",
        "missing-port",
        "missing-host",
        "duplicate-host",
        "foreign-origin",
        "https-origin",
        "null-origin",
        "post-missing-origin",
        "put-missing-origin",
        "delete-missing-origin",
        "duplicate-origin",
        "sec-fetch-site-cross-site",
        "sec-fetch-site-same-site",
        "sec-fetch-site-unknown",
        "sec-fetch-site-duplicate",
    ],
)
def test_http_refused_with_403(method: str, headers: list[tuple[bytes, bytes]]) -> None:
    passed, sent = _run_guard(_http_scope(method=method, headers=headers))

    assert passed is False
    assert len(sent) == 2
    assert sent[0]["type"] == "http.response.start"
    assert sent[0]["status"] == 403
    response_headers = {k.lower(): v for k, v in sent[0]["headers"]}
    assert response_headers[b"content-type"] == b"text/plain"
    assert response_headers[b"x-content-type-options"] == b"nosniff"
    assert response_headers[b"content-security-policy"] == b"frame-ancestors 'none'"
    assert response_headers[b"x-frame-options"] == b"DENY"
    assert sent[1] == {"type": "http.response.body", "body": b"forbidden"}


@pytest.mark.parametrize(
    "headers",
    [
        [
            (b"host", f"127.0.0.1:{PORT}".encode()),
            (b"origin", f"http://127.0.0.1:{PORT}".encode()),
        ],
        [
            (b"Host", f"localhost:{PORT}".encode()),
            (b"Origin", f"http://localhost:{PORT}".encode()),
            (b"Sec-Fetch-Site", b"same-origin"),
        ],
        [
            (b"Host", f"LOCALHOST:{PORT}".encode()),
            (b"Origin", f"HTTP://LocalHost:{PORT}".encode()),
            (b"Sec-Fetch-Site", b"same-origin"),
        ],
    ],
    ids=["loopback", "localhost-same-origin-fetch", "mixed-case-origin"],
)
def test_websocket_allowed(headers: list[tuple[bytes, bytes]]) -> None:
    passed, sent = _run_guard(_ws_scope(headers=headers))

    assert passed is True
    assert sent == []


@pytest.mark.parametrize(
    "headers",
    [
        [(b"host", f"127.0.0.1:{PORT}".encode())],
        [
            (b"host", f"127.0.0.1:{PORT}".encode()),
            (b"origin", b"http://evil.example"),
        ],
        [
            (b"host", f"127.0.0.1:{PORT}".encode()),
            (b"origin", b"null"),
        ],
        [
            (b"host", f"evil.example:{PORT}".encode()),
            (b"origin", f"http://127.0.0.1:{PORT}".encode()),
        ],
        [
            (b"host", b"127.0.0.1:9999"),
            (b"origin", f"http://127.0.0.1:{PORT}".encode()),
        ],
        [
            (b"host", f"127.0.0.1:{PORT}".encode()),
            (b"origin", f"http://127.0.0.1:{PORT}".encode()),
            (b"sec-fetch-site", b"cross-site"),
        ],
        [
            (b"host", f"127.0.0.1:{PORT}".encode()),
            (b"origin", f"http://127.0.0.1:{PORT}".encode()),
            (b"sec-fetch-site", b"same-site"),
        ],
    ],
    ids=[
        "missing-origin",
        "foreign-origin",
        "null-origin",
        "dns-rebinding-host",
        "wrong-port",
        "sec-fetch-site-cross-site",
        "sec-fetch-site-same-site",
    ],
)
def test_websocket_refused_before_accept(headers: list[tuple[bytes, bytes]]) -> None:
    passed, sent = _run_guard(_ws_scope(headers=headers))

    assert passed is False
    assert len(sent) == 1
    assert sent[0]["type"] == "websocket.close"


def test_lifespan_passes_through() -> None:
    scope: dict[str, Any] = {"type": "lifespan", "asgi": {"version": "3.0"}}

    passed, sent = _run_guard(scope)

    assert passed is True
    assert sent == []
