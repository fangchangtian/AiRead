import asyncio

from app.infra.vector import notes
from app.modules.notes.units import fuse


async def lookup(user, book, rows, query, mode="both", limit=10, restrict=False):
    versions = {unit["id"]: str(row.revision) for row in rows if row.state == "ready" for unit in row.units}
    if not versions:
        return [], ["pending"]
    try:
        (vector,) = await notes.embed([query])
        routes, failed = await asyncio.to_thread(
            notes.search, user, book, vector, mode, limit, list(versions) if restrict else None
        )
    except Exception:
        return [], ["unavailable"]
    valid = {
        field: [key for key, version in hits if versions.get(key) == version]
        for field, hits in routes.items()
    }
    return fuse(valid, limit), failed
