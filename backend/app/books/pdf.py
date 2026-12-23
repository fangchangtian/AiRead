"""Only expose a bitmap and verified character positions, never active PDF content."""

import asyncio
import json
from pathlib import Path
import os
import subprocess
import sys
from .models import InvalidBook

_slots = asyncio.Semaphore(2)


async def render(library, user, book, revision, number):
    async with _slots:
        version, text, _ = await library.store.document(user, book, revision)
        if not 0 <= number < len(version.pages):
            raise InvalidBook()
        fmt, data, _ = await library.store.source(user, book)
        if fmt != "pdf":
            raise InvalidBook()
        start = version.pages[number]
        end = (
            version.pages[number + 1] - 1
            if number + 1 < len(version.pages)
            else len(text)
        )
        try:
            proc = await asyncio.to_thread(
                subprocess.run,
                [
                    sys.executable,
                    "-I",
                    str(Path(__file__).with_name("_document.py")),
                    "page",
                    str(number),
                ],
                input=data,
                env={
                    name: os.environ[name]
                    for name in ("SystemRoot", "TEMP", "TMP", "LANG")
                    if name in os.environ
                },
                capture_output=True,
                timeout=20,
                check=True,
            )
            page = json.loads(proc.stdout)
        except (subprocess.SubprocessError, ValueError) as exc:
            raise InvalidBook() from exc
        if page.pop("text") != text[start:end]:
            page["boxes"] = []
        return dict(**page, start=start, end=end)
