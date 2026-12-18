"""Browser actions for The Internet's sign-in and dropdown exercises."""

from typing import Literal

from sta_fw import App
from sta_fw.secrets import Secret

from .pages.dropdown import DropdownPage
from .pages.login import LoginPage
from .pages.secure import SecurePage


class TheInternet(App):
    """The public browser practice app."""

    def _submit_sign_in(self, username: Secret | str, *, invalid_password: bool = False) -> None:
        login = LoginPage(self).open()
        login.username.fill(username.reveal() if isinstance(username, Secret) else username)
        suffix = "-invalid" if invalid_password else ""
        login.password.fill(self.secret("THE_INTERNET_PASSWORD").reveal() + suffix)
        login.sign_in.click()

    def sign_in(self) -> None:
        """Sign in with the public practice account, reusing the saved sign-in while it works."""
        signed_in = SecurePage(self).heading
        if self.use_saved_sign_in(signed_in, url=SecurePage.path):
            return
        self._submit_sign_in(self.secret("THE_INTERNET_USERNAME"))
        # A code, passkey or captcha step would go to a person here; this site has none.
        self.wait_until_signed_in(signed_in)

    def sign_in_with_wrong_password(self) -> None:
        """Submit the practice username with a deliberately altered password."""
        self._submit_sign_in(self.secret("THE_INTERNET_USERNAME"), invalid_password=True)

    def sign_in_as(self, username: str) -> None:
        """Submit a supplied username with the public practice password."""
        self._submit_sign_in(username)

    def expect_signed_in(self) -> None:
        """Check that the secure area opened."""
        self.expect(SecurePage(self).heading).to_be_visible()

    def sign_out(self) -> None:
        """Sign out and verify the secure area redirects to the login form."""
        secure = SecurePage(self)
        secure.sign_out.click()
        secure.open()
        self.expect(self.page).to_have_url(self.address(LoginPage.path))
        self.expect_signed_out()

    def expect_signed_out(self) -> None:
        """Check that the login form is shown again."""
        self.expect(LoginPage(self).heading).to_be_visible()

    def expect_sign_in_refused(self, field: Literal["username", "password"]) -> None:
        """Check that the login form explains which input was refused."""
        self.expect_signed_out()
        self.expect(LoginPage(self).messages).to_contain_text(f"Your {field} is invalid!")

    def select_option(self, number: int) -> None:
        """Open the dropdown page and pick the numbered option."""
        DropdownPage(self).open().choices.select_option(label=f"Option {number}")

    def expect_selected_option(self, number: int) -> None:
        """Check the value displayed by the dropdown."""
        self.expect(DropdownPage(self).choices).to_have_value(str(number))
