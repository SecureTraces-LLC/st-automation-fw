"""Sign in and out through The Internet's practice form."""

import pytest
from apps.the_internet.actions import TheInternet

from sta_fw import step

pytestmark = [
    pytest.mark.smoke,
    pytest.mark.ui,
    pytest.mark.no_screenshots,
    pytest.mark.ref(site="The Internet /login"),
]


@pytest.mark.case_id("AUTH-1")
def test_practice_user_can_sign_in_and_out(the_internet: TheInternet) -> None:
    """The practice user enters the secure area and can sign out."""
    with step("Sign in and check the secure area opens"):
        the_internet.sign_in()
        the_internet.expect_signed_in()
    with step("Sign out and check the secure area requires sign-in again"):
        the_internet.sign_out()


@pytest.mark.case_id("AUTH-2")
def test_wrong_password_is_refused(the_internet: TheInternet) -> None:
    """The practice user is refused with a wrong password."""
    with step("Submit the practice username with a wrong password"):
        the_internet.sign_in_with_wrong_password()
    with step("Check the login form reports an invalid password"):
        the_internet.expect_sign_in_refused("password")
