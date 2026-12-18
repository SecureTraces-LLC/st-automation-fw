from __future__ import annotations

from pathlib import Path
from typing import cast

from playwright.sync_api import Browser, Page

from sta_fw.apps import App, BrowserProvider
from sta_fw.base_page import BasePage
from sta_fw.config import AppEnvironment


class _FakePage:
    def __init__(self) -> None:
        self.visited: list[str] = []

    def goto(self, url: str) -> None:
        self.visited.append(url)


class _FakeTracing:
    def start(
        self,
        *,
        screenshots: bool = False,
        snapshots: bool = False,
        sources: bool = False,
    ) -> None:
        del screenshots, snapshots, sources

    def stop(self, *, path: Path | None = None) -> None:
        del path


class _FakeContext:
    def __init__(self, page: _FakePage) -> None:
        self._page = page
        self.timeout: int | None = None
        self.closed = False
        self.tracing = _FakeTracing()

    def add_init_script(self, script: str) -> None:

        del script

    def set_default_timeout(self, timeout: int) -> None:
        self.timeout = timeout

    def new_page(self) -> _FakePage:
        return self._page

    def close(self) -> None:
        self.closed = True


class _FakeBrowser:
    def __init__(self, page: _FakePage) -> None:
        self._page = page
        self.base_url: str | None = None
        self.context: _FakeContext | None = None

    def new_context(self, *, base_url: str | None = None) -> _FakeContext:
        self.base_url = base_url
        self.context = _FakeContext(self._page)
        return self.context


class _FakeProvider(BrowserProvider):
    def __init__(self, browser: _FakeBrowser) -> None:
        super().__init__()
        self._fake = browser

    def get_browser(self) -> Browser:
        return cast(Browser, self._fake)


class _OrdersPage(BasePage):
    path = "/orders"


def test_open_goes_to_the_subclass_path_and_returns_the_same_object() -> None:
    fake = _FakePage()
    orders = _OrdersPage(cast(Page, fake))

    assert orders.open() is orders
    assert fake.visited == ["/orders"]


def test_base_path_is_the_site_root() -> None:
    fake = _FakePage()

    BasePage(cast(Page, fake)).open()

    assert fake.visited == ["/"]


def test_accepts_app_and_opens_its_page() -> None:
    fake_page = _FakePage()
    fake_browser = _FakeBrowser(fake_page)
    app = App(
        "shop",
        "qa",
        AppEnvironment(ui_url="http://127.0.0.1:8000", timeout_ms=4_000),
        _FakeProvider(fake_browser),
    )

    orders = _OrdersPage(app).open()

    assert orders.page is cast(Page, fake_page)
    assert fake_page.visited == ["http://127.0.0.1:8000/orders"]
    assert fake_browser.base_url == "http://127.0.0.1:8000"
    assert fake_browser.context is not None
    assert fake_browser.context.timeout == 4_000
    assert app.used is True
    App._release(app)
    assert fake_browser.context.closed is True
