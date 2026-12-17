"""Try a public API username on the practice sign-in form."""

import pytest
from apps.jsonplaceholder.actions import JsonPlaceholder
from apps.the_internet.actions import TheInternet

from sta_fw import step


@pytest.mark.case_id("AUTH-3")
@pytest.mark.smoke
@pytest.mark.ui
@pytest.mark.api
@pytest.mark.no_screenshots
@pytest.mark.ref(site=["JSONPlaceholder /users/1", "The Internet /login"])
def test_external_user_is_refused(
    jsonplaceholder: JsonPlaceholder, the_internet: TheInternet
) -> None:
    """A JSONPlaceholder user cannot sign in to the practice account."""
    with step("Read a public username from JSONPlaceholder"):
        user = jsonplaceholder.user(1)
    with step("Submit that username through The Internet's login form"):
        the_internet.sign_in_as(user.username)
    with step("Check the login form reports an invalid username"):
        the_internet.expect_sign_in_refused("username")
