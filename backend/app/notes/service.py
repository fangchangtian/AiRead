from pydantic import ValidationError
from app.shared.ids import new_ulid
from .models import Note, Invalid, Missing, Conflict


class Notebook:
    def __init__(self, store, books, sessions):
        self.store = store
        self.books = books
        self.sessions = sessions

    async def create(self, user, book, note):
        await self.books.store.get(user, book)
        content = note.model_dump(mode="json")
        content["tags"] = list(dict.fromkeys(note.tags))
        source = None
        if note.kind == "turn":
            session = await self.sessions.get(user, note.session_id)
            if session.book_id != book:
                raise Missing()
            history = await self.sessions.history(user, note.session_id)
            turn = next((t for t in history if t.turn_id == note.turn_id), None)
            if not turn:
                raise Missing()
            content["session_id"] = turn.session_id
            content["source"] = turn.model_dump(mode="json")
            source = "turn:" + turn.turn_id
        elif note.kind == "excerpt":
            a = note.anchor
            if a.book_id != book or not 0 < a.end - a.start <= 100000:
                raise Invalid()
            content["source"] = (await self.books.resolve(user, a)).model_dump(
                mode="json"
            )
            source = f"excerpt:{a.version_id}:{a.start}:{a.end}"
        return await self.store.save(user, book, "note", content, source=source)

    async def edit(self, user, book, key, edit):
        row = await self.store.get(user, book, "note", key)
        if row["revision"] != edit.revision:
            raise Conflict()
        old = row["content"]
        payload = {k: v for k, v in old.items() if k != "source"}
        payload.update(edit.model_dump(exclude_none=True, exclude={"revision"}))
        try:
            data = Note.model_validate(payload).model_dump(mode="json")
        except ValidationError as exc:
            raise Invalid() from exc
        data["tags"] = list(dict.fromkeys(data["tags"]))
        return await self.store.save(
            user, book, "note", old | data, key=key, revision=edit.revision
        )

    async def draft(self, user, book, draft, key=None, revision=None):
        original = {}
        if key:
            old = await self.store.get(user, book, "draft", key)
            if old["revision"] != revision:
                raise Conflict()
            original = {
                b["block_id"]: b
                for ch in old["content"]["chapters"]
                for b in ch["blocks"]
                if b["kind"] == "note"
            }
        else:
            await self.books.store.get(user, book)
        content = draft.model_dump()
        notes = {}
        size = 0
        for chapter in content["chapters"]:
            for i, block in enumerate(chapter["blocks"]):
                if block["kind"] == "text":
                    size += len(block["text"])
                    continue
                note = block["note_id"]
                bid = block["block_id"]
                if bid:
                    prior = original.pop(bid, None)
                    if not prior or prior["note_id"] != note:
                        raise Invalid()
                    if not block["sync"]:
                        chapter["blocks"][i] = prior
                        continue
                if note not in notes:
                    notes[note] = await self.store.get(user, book, "note", note)
                row = notes[note]
                if row["deleted"]:
                    raise Missing()
                size += len(str(row["content"]))
                if size > 2000000:
                    raise Invalid()
                chapter["blocks"][i] = dict(
                    kind="note",
                    note_id=note,
                    block_id=bid or new_ulid(),
                    revision=row["revision"],
                    snapshot=row["content"],
                )
        return await self.store.save(
            user, book, "draft", content, key=key, revision=revision
        )

    async def detail(self, user, book, key):
        row = await self.store.get(user, book, "draft", key)
        notes = {}
        for chapter in row["content"]["chapters"]:
            for block in chapter["blocks"]:
                if block["kind"] == "note":
                    note = block["note_id"]
                    if note not in notes:
                        try:
                            notes[note] = await self.store.get(user, book, "note", note)
                        except Missing:
                            notes[note] = None
                    current = notes[note]
                    block["status"] = (
                        "deleted"
                        if not current or current["deleted"]
                        else "updated"
                        if current["content"] != block["snapshot"]
                        else "current"
                    )
        return row
