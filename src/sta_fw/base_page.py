"""Page Object base: a page knows its path and its locators; tests never hold raw selectors."""

from __future__ import annotations

from typing import ClassVar, Self

from playwright.sync_api import Page

from sta_fw.apps import App


class BasePage:
    path: ClassVar[str] = "/"

    def __init__(self, page: Page | App) -> None:
        self.page: Page = page.page if isinstance(page, App) else page
        self._app = page if isinstance(page, App) else None

    def open(self) -> Self:
        # Made absolute from the app's ui_url: a My browser context has no base_url. A bare page
        # still goes relative to its context's base_url.
        self.page.goto(self.path if self._app is None else self._app.address(self.path))
        return self
