"""Append-only packaged migrations. Run under one explicit transaction."""

from hashlib import sha256
from importlib.resources import files

from psycopg import AsyncCursor, sql

from ai_read_harness.exceptions import StorageError


class SchemaMismatch(StorageError):
    code = "POSTGRES_SCHEMA_MISMATCH"


def _scripts() -> tuple[tuple[str, str, str], ...]:
    directory = files(__package__).joinpath("migrations")
    result = []
    for path in sorted(directory.iterdir(), key=lambda item: item.name):
        if not path.name.endswith(".sql"):
            continue
        if not path.name.startswith(f"{len(result) + 1:04d}_"):
            raise SchemaMismatch(
                "Migration versions must start at 1 and be consecutive"
            )
        # Normalize CRLF before hashing so wheels built on Windows and Linux agree.
        body = path.read_text(encoding="utf-8")
        result.append((path.name, sha256(body.encode()).hexdigest(), body))
    if not result:
        raise SchemaMismatch("No packaged migrations found")
    return tuple(result)


_SCRIPTS = _scripts()
LATEST = len(_SCRIPTS)


async def inspect_schema(cur: AsyncCursor, schema: str) -> int:
    await cur.execute(
        """SELECT c.relkind FROM pg_catalog.pg_class c
           JOIN pg_catalog.pg_namespace n ON c.relnamespace = n.oid
           WHERE n.nspname = %s AND c.relname = 'schema_migrations'""",
        (schema,),
    )
    row = await cur.fetchone()
    if row is None:
        return 0
    if row != ("r",):
        raise SchemaMismatch("Expected a migration history table")
    await cur.execute(
        sql.SQL("SELECT version, filename, checksum FROM {} ORDER BY version").format(
            sql.Identifier(schema, "schema_migrations")
        )
    )
    rows = await cur.fetchall()
    expected = [
        (i, name, checksum) for i, (name, checksum, _) in enumerate(_SCRIPTS, 1)
    ]
    if not rows or rows != expected[: len(rows)]:
        raise SchemaMismatch("Unknown, missing or modified migration")
    return len(rows)


async def migrate_schema(cur: AsyncCursor, schema: str) -> int:
    # A transaction-scoped advisory lock works even before the schema exists.
    await cur.execute(
        "SELECT pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(%s, 0))",
        ("ai_read_harness:" + schema,),
    )
    current = await inspect_schema(cur, schema)
    if current == LATEST:
        return current
    identifier = sql.Identifier(schema)
    await cur.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(identifier))
    for version, (name, checksum, body) in enumerate(_SCRIPTS[current:], current + 1):
        await cur.execute(sql.SQL(body).format(schema=identifier))
        await cur.execute(
            sql.SQL(
                "INSERT INTO {} (version, filename, checksum) VALUES (%s, %s, %s)"
            ).format(sql.Identifier(schema, "schema_migrations")),
            (version, name, checksum),
        )
    return LATEST
