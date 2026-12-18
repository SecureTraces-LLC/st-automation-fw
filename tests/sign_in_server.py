"""A local sign-in site for browser tests: a form, then a code or passkey step, then a home page."""

from __future__ import annotations

import secrets
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Literal

type SecondStep = Literal["none", "code", "passkey"]

_PAGE = (
    "<!DOCTYPE html>\n"
    '<html lang="en">\n<head><meta charset="utf-8"><title>{title}</title></head>\n'
    "<body><main><h1>{title}</h1>{body}</main></body>\n</html>\n"
)
_LOGIN = (
    '<form action="/login/submit" method="get">'
    '<p><label>Email <input name="email" autocomplete="username"></label></p>'
    '<p><label>Password <input type="password" name="password"></label></p>'
    "<button>Sign in</button></form>"
)
_CODE = (
    "<p>Enter the code we sent to your email.</p>"
    '<form action="/code/submit" method="get">'
    '<p><label>Code <input name="code" autocomplete="one-time-code" inputmode="numeric"></label>'
    "</p><button>Verify</button></form>"
)
_PASSKEY = (
    "<p>Use your security key.</p>"
    "<script>"
    "navigator.credentials.get({publicKey: {challenge: new Uint8Array(32), timeout: 60000}})"
    ".catch(() => {});"
    "</script>"
)
_HOME = "<p>You are signed in.</p><button>Sign out</button>"


@dataclass
class SignInSite:
    second_step: SecondStep = "none"
    token: str = field(default_factory=lambda: secrets.token_hex(8))
    form_posts: int = 0
    base_url: str = ""
    # None sends a session cookie, which a browser drops when it closes.
    cookie_max_age: int | None = None

    def expire_sign_ins(self) -> None:
        self.token = secrets.token_hex(8)


def _handler(site: SignInSite) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path == "/login":
                self._page("Sign in", _LOGIN)
            elif path == "/login/submit":
                site.form_posts += 1
                if site.second_step == "code":
                    self._redirect("/code")
                elif site.second_step == "passkey":
                    self._redirect("/passkey")
                else:
                    self._redirect("/home", signed_in=True)
            elif path == "/code":
                self._page("Verify it is you", _CODE)
            elif path == "/code/submit":
                self._redirect("/home", signed_in=True)
            elif path == "/passkey":
                self._page("Verify it is you", _PASSKEY)
            elif path == "/home":
                if self._signed_in():
                    self._page("Home", _HOME)
                else:
                    self._redirect("/login")
            else:
                self.send_response(HTTPStatus.NOT_FOUND)
                self.end_headers()

        def _signed_in(self) -> bool:
            cookie = SimpleCookie(self.headers.get("Cookie", ""))
            morsel = cookie.get("session")
            return morsel is not None and morsel.value == site.token

        def _page(self, title: str, body: str) -> None:
            encoded = _PAGE.format(title=title, body=body).encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def _redirect(self, target: str, *, signed_in: bool = False) -> None:
            self.send_response(HTTPStatus.FOUND)
            self.send_header("Location", target)
            if signed_in:
                lifetime = "" if site.cookie_max_age is None else f"; Max-Age={site.cookie_max_age}"
                self.send_header("Set-Cookie", f"session={site.token}; Path=/; HttpOnly{lifetime}")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    return Handler


@contextmanager
def run_sign_in_site(
    second_step: SecondStep = "none", *, cookie_max_age: int | None = None
) -> Iterator[SignInSite]:
    site = SignInSite(second_step=second_step, cookie_max_age=cookie_max_age)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(site))
    site.base_url = f"http://127.0.0.1:{server.server_port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield site
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)


SIGN_IN_ACTIONS = """from datetime import timedelta

from sta_fw import App


class Shop(App):
    def sign_in(self) -> None:
        \"\"\"Sign in, reusing the saved sign-in while it works.\"\"\"
        signed_in = self.page.get_by_role("button", name="Sign out")
        if self.use_saved_sign_in(signed_in, url="/home"):
            return
        self.page.goto("/login")
        self.page.get_by_label("Email").fill("person@example.test")
        self.page.get_by_label("Password").fill("not-a-real-password")
        self.page.get_by_role("button", name="Sign in").click()
        self.wait_until_signed_in(signed_in, within=timedelta(seconds={within}))
"""
