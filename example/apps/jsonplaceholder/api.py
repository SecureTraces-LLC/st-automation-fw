"""Requests and response models for public posts, users and comments."""

from httpx import Client
from pydantic import BaseModel, Field, TypeAdapter


class Post(BaseModel):
    id: int
    user_id: int = Field(alias="userId")
    title: str


class User(BaseModel):
    id: int
    username: str


class Comment(BaseModel):
    id: int
    post_id: int = Field(alias="postId")


_COMMENTS = TypeAdapter(list[Comment])


def read_post(client: Client, post_id: int) -> Post:
    response = client.get(f"/posts/{post_id}")
    response.raise_for_status()
    return Post.model_validate_json(response.content)


def read_user(client: Client, user_id: int) -> User:
    response = client.get(f"/users/{user_id}")
    response.raise_for_status()
    return User.model_validate_json(response.content)


def read_post_comments(client: Client, post_id: int) -> list[Comment]:
    response = client.get(f"/posts/{post_id}/comments")
    response.raise_for_status()
    return _COMMENTS.validate_json(response.content)
