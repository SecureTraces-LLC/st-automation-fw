"""The page with a two-option dropdown."""

from playwright.sync_api import Locator

from sta_fw.base_page import BasePage


class DropdownPage(BasePage):
    path = "/dropdown"

    @property
    def choices(self) -> Locator:
        return self.page.get_by_role("combobox")
