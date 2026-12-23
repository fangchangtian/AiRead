"""Process-local guest grants. Only the public generation travels with a question."""

import asyncio
import re
import secrets
from dataclasses import dataclass
from time import monotonic

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, SecretStr
from app.shared.auth import get_current_user_id
from app.shared.exceptions import ApplicationError, DependencyUnavailable
from app.shared.http import ApiResponse
from app.shared.request_context import get_request_id
from app.infrastructure.deepseek import DeepSeekConfig, DeepSeekModelAdapter

router = APIRouter(prefix="/reading")
TTL = 1800


class KeyRequired(ApplicationError):
    status_code = 409
    code = "KEY_REQUIRED"
    message = "授权已失效，请重新设置 DeepSeek Key 后再提问"


class KeyBody(BaseModel):
    key: SecretStr


@dataclass(frozen=True)
class Grant:
    generation: str
    key: SecretStr
    until: float
    timer: asyncio.TimerHandle


class GuestKeys:
    def __init__(self, client):
        self.client = client
        self.entries: dict[str, Grant] = {}

    def clear(self, user):
        old = self.entries.pop(user, None)
        if old:
            old.timer.cancel()

    def close(self):
        for user in list(self.entries):
            self.clear(user)

    def put(self, user, key):
        if not re.fullmatch(r"sk-[a-zA-Z0-9_-]{12,200}", key.get_secret_value()):
            raise KeyRequired("DeepSeek Key 格式不正确")
        if user not in self.entries and len(self.entries) >= 1024:
            raise DependencyUnavailable()
        self.clear(user)
        timer = asyncio.get_running_loop().call_later(TTL, self.clear, user)
        self.entries[user] = Grant(secrets.token_hex(16), key, monotonic() + TTL, timer)

    def status(self, user):
        entry = self.entries.get(user)
        if entry and entry.until > monotonic():
            return dict(
                generation=entry.generation, seconds=int(entry.until - monotonic())
            )
        return dict(generation=None, seconds=0)

    def require(self, user, generation):
        entry = self.entries.get(user)
        if not entry or entry.generation != generation or entry.until <= monotonic():
            raise KeyRequired()
        return entry.key

    def adapter(self, user, generation):
        async def reserve():
            self.require(user, generation)

        return DeepSeekModelAdapter(
            self.client,
            DeepSeekConfig(api_key=self.require(user, generation)),
            reserve=reserve,
        )


def status(request: Request, user: str = Depends(get_current_user_id)):
    return ApiResponse(
        data=request.app.state.keys.status(user), request_id=get_request_id(request)
    )


@router.put("/key")
async def put(
    request: Request, body: KeyBody, user: str = Depends(get_current_user_id)
):
    request.app.state.keys.put(user, body.key)
    return status(request, user)


@router.delete("/key")
async def delete(request: Request, user: str = Depends(get_current_user_id)):
    request.app.state.keys.clear(user)
    return status(request, user)


@router.get("/key")
async def get(request: Request, user: str = Depends(get_current_user_id)):
    return status(request, user)
