"""The secure area for a signed-in practice user."""

from playwright.sync_api import Locator

from sta_fw.base_page import BasePage


class SecurePage(BasePage):
    path = "/secure"

    @property
    def heading(self) -> Locator:
        return self.page.get_by_role("heading", name="Secure Area", exact=True)

    @property
    def sign_out(self) -> Locator:
        return self.page.get_by_role("link", name="Logout")
