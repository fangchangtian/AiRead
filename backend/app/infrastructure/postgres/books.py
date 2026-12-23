"""Staged objects are immutable and invisible until Task delivery."""

import asyncio
from functools import wraps
from hashlib import sha256
from psycopg import OperationalError
from uuid import uuid4
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool
from app.books.models import Book, BookVersion, MissingBook, NotReady, InvalidBook

_COLUMNS = "book_id,filename,title,format,version_id,index_id"

# Only the approved DOCX, never a guest upload selected by title.
_DEFAULT_DIGEST = "e0dd745e327caecca68e78dc7f5c4849a95571984f279bf94d1c3f2e5b890c80"


async def add_guest_book(conn, user):
    """Called once in the guest creation transaction. Keep owner-local FK targets
    for notes and conversations, but pin the original immutable published data.
    """
    row = await (
        await conn.execute(
            """SELECT b.book_id,b.version_id,b.index_id,i.recipe
        FROM ai_read_app.books b
        JOIN ai_read_app.book_versions v USING(book_id,version_id)
        JOIN ai_read_app.book_indexes i USING(book_id,version_id,index_id)
        WHERE b.digest=%s AND b.shared_book_id IS NULL AND v.published
        ORDER BY b.created_at,b.book_id LIMIT 1""",
            (_DEFAULT_DIGEST,),
        )
    ).fetchone()
    if not row:
        return
    source, version, index, recipe = row
    book = uuid4().hex
    await conn.execute(
        """INSERT INTO ai_read_app.books
        (book_id,user_id,filename,title,format,digest,source,shared_book_id)
        SELECT %s,%s,'韩昌黎文集（20240324）.docx','韩昌黎文集','docx',digest,''::bytea,book_id
        FROM ai_read_app.books WHERE book_id=%s""",
        (book, user, source),
    )
    await conn.execute(
        """INSERT INTO ai_read_app.book_versions
        (book_id,version_id,body,pages,chapters,published)
        VALUES (%s,%s,'','{}','[]',true)""",
        (book, version),
    )
    await conn.execute(
        """INSERT INTO ai_read_app.book_indexes
        (book_id,version_id,index_id,recipe,chunks) VALUES (%s,%s,%s,%s,''::bytea)""",
        (book, version, index, recipe),
    )
    await conn.execute(
        "UPDATE ai_read_app.books SET version_id=%s,index_id=%s WHERE book_id=%s",
        (version, index, book),
    )


def _retry_idempotent(operation):
    """Retry immutable reads/inserts only, always with a fresh transaction."""

    @wraps(operation)
    async def call(*args, **kwargs):
        for attempt in range(3):
            try:
                return await operation(*args, **kwargs)
            except OperationalError as exc:
                if attempt == 2 or (
                    exc.sqlstate and not exc.sqlstate.startswith(("08", "40"))
                ):
                    raise
                await asyncio.sleep(0.1 * (2**attempt))

    return call


def _book(row):
    if not row:
        raise MissingBook()
    return Book(**dict(zip(Book.model_fields, row, strict=True)))


class PostgresBooks:
    def __init__(self, pool: AsyncConnectionPool, guest_storage_mib=1024):
        self.pool = pool
        self.guest_bytes = guest_storage_mib * 1024**2

    async def upload(self, user, filename, title, fmt, data):
        digest = sha256(data).hexdigest()
        async with self.pool.connection() as conn:
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 734119))", (user,)
            )
            cur = await conn.execute(
                f"SELECT {_COLUMNS} FROM ai_read_app.books WHERE user_id=%s AND digest=%s",
                (user, digest),
            )
            if row := await cur.fetchone():
                return _book(row)
            cur = await conn.execute(
                "SELECT count(*) FROM ai_read_app.books WHERE user_id=%s AND shared_book_id IS NULL",
                (user,),
            )
            if (await cur.fetchone())[0] >= (5 if user.startswith("guest_") else 200):
                raise InvalidBook("书库数量已达上限")
            if user.startswith("guest_"):
                from .quota import GuestLimit

                await conn.execute("SELECT pg_advisory_xact_lock(734119, 1)")
                used = await conn.execute(
                    "SELECT coalesce(sum(octet_length(source)),0) FROM ai_read_app.books "
                    "WHERE starts_with(user_id, 'guest_')"
                )
                if (await used.fetchone())[0] + len(data) > self.guest_bytes:
                    raise GuestLimit("体验站上传容量已满，现有书籍仍可阅读")
            cur = await conn.execute(
                f"""INSERT INTO ai_read_app.books
            (book_id,user_id,filename,title,format,digest,source)
            VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING {_COLUMNS}""",
                (uuid4().hex, user, filename, title, fmt, digest, data),
            )
            return _book(await cur.fetchone())

    async def list_books(self, user):
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                f"SELECT {_COLUMNS} FROM ai_read_app.books WHERE user_id=%s ORDER BY created_at DESC,book_id",
                (user,),
            )
            return [_book(row) for row in await cur.fetchall()]

    async def get(self, user, book_id):
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                f"SELECT {_COLUMNS} FROM ai_read_app.books WHERE user_id=%s AND book_id=%s",
                (user, book_id),
            )
            return _book(await cur.fetchone())

    @_retry_idempotent
    async def source(self, user, book_id):
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """SELECT s.format,s.source,b.digest FROM ai_read_app.books b
                JOIN ai_read_app.books s ON s.book_id=coalesce(b.shared_book_id,b.book_id)
                WHERE b.user_id=%s AND b.book_id=%s""",
                (user, book_id),
            )
            row = await cur.fetchone()
            if not row:
                raise MissingBook()
            if sha256(row[1]).hexdigest() != row[2]:
                raise InvalidBook()
            return row

    @_retry_idempotent
    async def stage(self, user, book_id, version_id, doc, index_id, recipe, chunks):
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT 1 FROM ai_read_app.books WHERE user_id=%s AND book_id=%s AND shared_book_id IS NULL",
                (user, book_id),
            )
            if not await cur.fetchone():
                raise MissingBook()
            await conn.execute(
                """INSERT INTO ai_read_app.book_versions
                (book_id,version_id,body,pages,chapters) VALUES (%s,%s,%s,%s,%s)
                ON CONFLICT DO NOTHING""",
                (
                    book_id,
                    version_id,
                    doc["text"],
                    doc["pages"],
                    Jsonb(doc["chapters"]),
                ),
            )
            await conn.execute(
                """INSERT INTO ai_read_app.book_indexes
                (book_id,version_id,index_id,recipe,chunks) VALUES (%s,%s,%s,%s,%s)
                ON CONFLICT DO NOTHING""",
                (book_id, version_id, index_id, recipe, chunks),
            )

    async def published_length(self, user, book_id, version_id):
        if len(version_id) != 64 or not version_id.isalnum():
            raise MissingBook()
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """SELECT char_length(v.body) FROM ai_read_app.book_versions v
                    JOIN ai_read_app.books b ON v.book_id=coalesce(b.shared_book_id,b.book_id)
                    WHERE b.user_id=%s AND b.book_id=%s AND v.version_id=%s AND v.published
                    AND (b.shared_book_id IS NULL OR b.version_id=v.version_id)""",
                (user, book_id, version_id),
            )
            row = await cur.fetchone()
            if not row:
                raise MissingBook()
            return row[0]

    async def document(self, user, book_id, version_id=None, *, search=False):
        book = await self.get(user, book_id)
        if version_id is None:
            version_id = book.version_id
        if version_id is None:
            raise NotReady()
        if len(version_id) != 64 or not version_id.isalnum():
            raise MissingBook()
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """SELECT body,pages,chapters,v.book_id FROM ai_read_app.book_versions v
                JOIN ai_read_app.books b ON v.book_id=coalesce(b.shared_book_id,b.book_id)
                WHERE b.user_id=%s AND b.book_id=%s AND v.version_id=%s AND published
                AND (b.shared_book_id IS NULL OR b.version_id=v.version_id)""",
                (user, book_id, version_id),
            )
            row = await cur.fetchone()
            if not row:
                raise MissingBook()
            body, pages, chapters, content_id = row
            version = BookVersion(
                book_id=book_id,
                version_id=version_id,
                length=len(body),
                pages=pages,
                chapters=chapters,
            )
            index = None
            if search:
                cur = await conn.execute(
                    """SELECT index_id,recipe,chunks FROM ai_read_app.book_indexes
                    WHERE book_id=%s AND version_id=%s AND index_id=%s""",
                    (content_id, version_id, book.index_id),
                    binary=True,
                )
                index = await cur.fetchone()
                if not index:
                    raise NotReady()
            return version, body, index


async def publish_book(conn, task):
    book_id = task.input["book_id"]
    result = task.result
    if result["book_id"] != book_id:
        raise InvalidBook()
    args = (result["version_id"], result["index_id"], book_id, task.user_id)
    cur = await conn.execute(
        """UPDATE ai_read_app.books SET version_id=%s,index_id=%s
        WHERE book_id=%s AND user_id=%s""",
        args,
    )
    if cur.rowcount != 1:
        raise MissingBook()
    await conn.execute(
        "UPDATE ai_read_app.book_versions SET published=true WHERE book_id=%s AND version_id=%s",
        (book_id, result["version_id"]),
    )
