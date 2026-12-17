"""The public practice sign-in form."""

from playwright.sync_api import Locator

from sta_fw.base_page import BasePage


class LoginPage(BasePage):
    path = "/login"

    @property
    def heading(self) -> Locator:
        return self.page.get_by_role("heading", name="Login Page", exact=True)

    @property
    def username(self) -> Locator:
        return self.page.get_by_label("Username", exact=True)

    @property
    def password(self) -> Locator:
        return self.page.get_by_label("Password", exact=True)

    @property
    def sign_in(self) -> Locator:
        return self.page.get_by_role("button", name="Login")

    @property
    def messages(self) -> Locator:
        return self.page.get_by_role("region", name="Messages", exact=True)
