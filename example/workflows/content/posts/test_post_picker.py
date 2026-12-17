"""Use a public post ID to select a matching option in the browser."""

import pytest
from apps.jsonplaceholder.actions import JsonPlaceholder
from apps.the_internet.actions import TheInternet

from sta_fw import step


@pytest.mark.case_id("POST-3")
@pytest.mark.smoke
@pytest.mark.ui
@pytest.mark.api
@pytest.mark.ref(site=["JSONPlaceholder /posts", "The Internet /dropdown"])
@pytest.mark.parametrize("post_id", [1, 2], ids=["first-post", "second-post"])
def test_select_option_for_public_post(
    jsonplaceholder: JsonPlaceholder, the_internet: TheInternet, post_id: int
) -> None:
    """The dropdown accepts the option numbered with the post's ID."""
    with step("Read the public post by ID"):
        post = jsonplaceholder.post(post_id)
        assert post.id == post_id
    with step("Select and verify the dropdown option matching the returned ID"):
        the_internet.select_option(post.id)
        the_internet.expect_selected_option(post.id)
