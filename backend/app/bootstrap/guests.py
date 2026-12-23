"""Anonymous browser access. Never accept an identity asserted by the client."""

import re
import secrets
from hashlib import sha256
from fastapi import Request, Response
from app.infrastructure.postgres.books import add_guest_book
from app.shared.exceptions import Unauthorized, DependencyUnavailable


def guest_identity(origin: str):
    secure = origin.startswith("https://")
    name = "__Host-reader" if secure else "local-reader"

    async def resolve(request: Request, response: Response) -> str:
        headers = request.headers
        if (
            headers.get("sec-fetch-site", "same-origin") != "same-origin"
            or headers.getlist("origin") not in ([], [origin])
            or (
                request.method not in ("GET", "HEAD")
                and headers.get("origin") != origin
            )
        ):
            raise Unauthorized()
        runtime = getattr(request.app.state, "task_runtime", None)
        if runtime is None or runtime.pool is None:
            raise DependencyUnavailable()
        token = request.cookies.get(name, "")
        response.headers["Cache-Control"] = "no-store"
        async with runtime.pool.connection() as conn:
            if re.fullmatch("[0-9a-f]{64}", token):
                row = await (
                    await conn.execute(
                        "SELECT user_id FROM ai_read_app.guests WHERE token_hash=%s AND expires_at>now()",
                        (sha256(token.encode()).hexdigest(),),
                    )
                ).fetchone()
                if row:
                    return row[0]
            if (
                request.scope["path"] != "/books/workspace/identity"
                or headers.get("x-reader-bootstrap") != "1"
            ):
                raise Unauthorized()
            token = secrets.token_hex(32)
            user = "guest_" + secrets.token_hex(16)
            await conn.execute(
                "INSERT INTO ai_read_app.guests(token_hash,user_id) VALUES (%s,%s)",
                (sha256(token.encode()).hexdigest(), user),
            )
            await add_guest_book(conn, user)
        response.set_cookie(
            name,
            token,
            max_age=604800,
            secure=secure,
            httponly=True,
            samesite="strict",
            path="/",
        )
        return user

    return resolve
