"""ASGI Host, Origin and Sec-Fetch-Site guard for the local NiceGUI dashboard."""

from __future__ import annotations

from collections.abc import Sequence

from starlette.types import ASGIApp, Message, Receive, Scope, Send

MIN_PORT = 1024
MAX_PORT = 65535

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_ALLOWED_FETCH_SITES = frozenset({"same-origin", "none"})
_WS_POLICY_VIOLATION = 1008
_FRAME_HEADERS: tuple[tuple[bytes, bytes], ...] = (
    (b"content-security-policy", b"frame-ancestors 'none'"),
    (b"x-frame-options", b"DENY"),
)


def validate_port(port: int) -> int:
    if isinstance(port, bool) or not (MIN_PORT <= port <= MAX_PORT):
        raise ValueError(f"port must be between {MIN_PORT} and {MAX_PORT}")
    return port


class RequestGuard:
    """Refuse HTTP and WebSocket requests whose Host, Origin or Sec-Fetch-Site is foreign."""

    def __init__(self, app: ASGIApp, port: int) -> None:
        valid_port = validate_port(port)
        self.app = app
        self._allowed_hosts = frozenset({f"127.0.0.1:{valid_port}", f"localhost:{valid_port}"})
        self._allowed_origins = frozenset({f"http://{host}" for host in self._allowed_hosts})

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        scope_type = scope["type"]
        if scope_type in ("http", "websocket") and not self._allowed(scope):
            if scope_type == "websocket":
                # Closing before accept turns the upgrade refusal into HTTP 403.
                await send({"type": "websocket.close", "code": _WS_POLICY_VIOLATION})
            else:
                await send(
                    {
                        "type": "http.response.start",
                        "status": 403,
                        "headers": [
                            (b"content-type", b"text/plain"),
                            (b"x-content-type-options", b"nosniff"),
                            *_FRAME_HEADERS,
                        ],
                    }
                )
                await send({"type": "http.response.body", "body": b"forbidden"})
            return

        if scope_type == "http":

            async def send_with_frame_headers(message: Message) -> None:
                if message["type"] == "http.response.start":
                    existing: list[tuple[bytes, bytes]] = list(message.get("headers", ()))
                    present = {name.lower() for name, _ in existing}
                    for name, value in _FRAME_HEADERS:
                        if name not in present:
                            existing.append((name, value))
                    message = {**message, "headers": existing}
                await send(message)

            await self.app(scope, receive, send_with_frame_headers)
            return

        await self.app(scope, receive, send)

    def _allowed(self, scope: Scope) -> bool:
        raw_headers: Sequence[tuple[bytes, bytes]] = scope.get("headers", ())
        hosts: list[str] = []
        origins: list[str] = []
        fetch_sites: list[str] = []
        for raw_name, raw_value in raw_headers:
            name = raw_name.decode("latin-1").lower()
            if name == "host":
                hosts.append(raw_value.decode("latin-1"))
            elif name == "origin":
                origins.append(raw_value.decode("latin-1"))
            elif name == "sec-fetch-site":
                fetch_sites.append(raw_value.decode("latin-1"))

        if len(hosts) != 1 or hosts[0].lower() not in self._allowed_hosts:
            return False
        if len(fetch_sites) > 1:
            return False
        if len(fetch_sites) == 1 and fetch_sites[0].strip().lower() not in _ALLOWED_FETCH_SITES:
            return False
        if len(origins) > 1:
            return False
        if len(origins) == 1:
            return origins[0].lower() in self._allowed_origins
        if scope["type"] == "websocket":
            return False
        method: str = scope["method"]
        return method in _SAFE_METHODS
