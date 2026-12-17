"""Page Object base: a page knows its path and its locators; tests never hold raw selectors."""

from __future__ import annotations

from typing import ClassVar, Self

from playwright.sync_api import Page

from sta_fw.apps import App


class BasePage:
    path: ClassVar[str] = "/"

    def __init__(self, page: Page | App) -> None:
        self.page: Page = page.page if isinstance(page, App) else page

    def open(self) -> Self:
        # Relative to the context's base_url, which the app config sets.
        self.page.goto(self.path)
        return self
