"""Identity dependency. A client-supplied identity is for local development only."""

from fastapi import Request

from app.shared.exceptions import Unauthorized


async def get_current_user_id() -> str:
    """Deny access until bootstrap installs an identity provider."""
    raise Unauthorized()


async def development_user_id(request: Request) -> str:
    values = request.headers.getlist("x-user-id")
    if len(values) != 1 or not (user_id := values[0].strip()) or "," in user_id:
        raise Unauthorized()
    return user_id
