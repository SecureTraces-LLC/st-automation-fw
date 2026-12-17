"""Actions that read data from JSONPlaceholder."""

from sta_fw import App

from .api import Comment, Post, User, read_post, read_post_comments, read_user


class JsonPlaceholder(App):
    """The public JSONPlaceholder REST app."""

    def post(self, post_id: int) -> Post:
        """Read a public post by ID."""
        return read_post(self.api, post_id)

    def user(self, user_id: int) -> User:
        """Read a public user by ID."""
        return read_user(self.api, user_id)

    def comments_for(self, post_id: int) -> list[Comment]:
        """List the comments for a public post."""
        return read_post_comments(self.api, post_id)
