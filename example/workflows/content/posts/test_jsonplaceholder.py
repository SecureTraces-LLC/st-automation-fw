"""Read posts and related resources through JSONPlaceholder."""

from collections.abc import Callable

import pytest
from apps.jsonplaceholder.actions import JsonPlaceholder
from pydantic import BaseModel

from sta_fw import eventually, step

pytestmark = [pytest.mark.smoke, pytest.mark.api, pytest.mark.read_only]


class PostSample(BaseModel):
    id: int
    author_username: str


@pytest.mark.case_id("POST-1")
@pytest.mark.ref(site=["JSONPlaceholder /posts", "JSONPlaceholder /users"])
def test_post_links_to_expected_author(
    jsonplaceholder: JsonPlaceholder, data: Callable[[str], object]
) -> None:
    """A known post links to its expected public author."""
    sample = PostSample.model_validate(data("first_post"))
    with step("Read the known post"):
        post = jsonplaceholder.post(sample.id)
        assert post.id == sample.id
        assert post.title.strip()
    with step("Follow the post's author link and verify the username"):
        author = jsonplaceholder.user(post.user_id)
        assert author.id == post.user_id
        assert author.username == sample.author_username


@pytest.mark.case_id("POST-2")
@pytest.mark.ref(site="JSONPlaceholder /posts/1/comments")
def test_known_comment_is_visible(jsonplaceholder: JsonPlaceholder) -> None:
    """The comments endpoint returns the known comment on the first post."""
    with step("Wait for the first post's known comment to appear in the API"):
        eventually(
            lambda: any(
                comment.id == 1 and comment.post_id == 1
                for comment in jsonplaceholder.comments_for(1)
            ),
            within="20s",
        )
