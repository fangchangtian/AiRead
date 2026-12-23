"""Run native document parsing outside the concurrent API process."""

import io
import json
import re
import os
import subprocess
import sys
import zipfile
from pathlib import Path
import ai_read_harness
from ai_read_harness.rag.parsing.errors import ParseError
from ai_read_harness.rag.parsing.txt import decode_text
from ai_read_harness.rag.parsing.source import headings
from ai_read_harness.rag.parsing.quality import evaluate_pages
from .models import InvalidBook

LIMIT = 30 * 1024 * 1024
MAX_CHARS = 3_000_000
MIMES = {
    "pdf": "application/pdf",
    "epub": "application/epub+zip",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "txt": "text/plain",
    "md": "text/markdown",
    "markdown": "text/markdown",
}


def validate(filename: str, mime: str | None, data: bytes) -> str:
    if (
        not 0 < len(data) <= LIMIT
        or not 0 < len(filename.strip()) <= 255
        or re.search(r"[/\\\x00-\x1f]", filename)
    ):
        raise InvalidBook()
    fmt = Path(filename).suffix.lower()[1:]
    if fmt == "doc":
        raise InvalidBook("请先用 Word 将旧版 .doc 文件另存为 .docx 再导入")
    if (
        fmt not in MIMES
        or mime not in (None, "application/octet-stream", MIMES[fmt])
        and not (fmt in ("md", "markdown") and mime == "text/plain")
    ):
        raise InvalidBook()
    if fmt == "pdf":
        if not data.startswith(b"%PDF-"):
            raise InvalidBook()
    elif fmt in ("epub", "docx"):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                entries = archive.infolist()
                if (
                    len(entries) > 5000
                    or sum(e.file_size for e in entries) > 64 * 1024**2
                    or len(set(archive.namelist())) != len(entries)
                    or any(
                        e.flag_bits & 1
                        or ".." in e.filename.split("/")
                        or e.filename.startswith("/")
                        or "\\" in e.filename
                        for e in entries
                    )
                ):
                    raise InvalidBook()
                if fmt == "docx":
                    required = {"[Content_Types].xml", "_rels/.rels", "word/document.xml"}
                    if not required.issubset(archive.namelist()):
                        raise InvalidBook("Word 文档结构不完整")
                elif (
                    "META-INF/container.xml" not in archive.namelist()
                    or archive.getinfo("mimetype").file_size != 20
                    or archive.read("mimetype") != b"application/epub+zip"
                ):
                    raise InvalidBook()
        except (KeyError, ValueError, RuntimeError, zipfile.BadZipFile, OSError) as exc:
            raise InvalidBook() from exc
    else:
        _decode(data)
    return fmt


def _decode(data):
    try:
        text = decode_text(data, preserve_spacing=True)
    except ParseError as exc:
        raise InvalidBook() from exc
    if len(text) > MAX_CHARS:
        raise InvalidBook()
    return text


def parse(fmt: str, data: bytes) -> dict:
    if fmt in ("txt", "md", "markdown"):
        text = _decode(data)
        chapters = []
        for start, level, title in headings(text, markdown=fmt != "txt"):
            if len(chapters) >= 10000:
                raise InvalidBook("目录条目过多")
            chapters.append(dict(level=level, title=title, start=start))
        return dict(text=text, pages=[], chapters=chapters)
    result = subprocess.run(
        [
            sys.executable, "-I", str(Path(__file__).with_name("_document.py")), fmt,
            str(Path(ai_read_harness.__file__).resolve().parent.parent),
            str(MAX_CHARS),
        ],
        input=data,
        env={
            name: os.environ[name]
            for name in ("SystemRoot", "TEMP", "TMP", "LANG")
            if name in os.environ
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=60,
        check=False,
    )
    if result.returncode == 78:
        raise ParserUnavailable()
    if result.returncode:
        raise DocumentRejected()
    doc = json.loads(result.stdout)
    if fmt == "pdf":
        starts = doc["pages"]
        ends = [p - 1 for p in starts[1:]] + [len(doc["text"])]
        pages = [doc["text"][a:b] for a, b in zip(starts, ends, strict=True)]
        # Keep short slide decks readable. Reject mostly empty or corrupt text.
        quality = evaluate_pages(pages, min_chars_per_page=1)
        if not quality.passed:
            raise NeedsOCR(len(starts))
    return doc


class ParserUnavailable(InvalidBook):
    pass


class DocumentRejected(InvalidBook):
    pass


class NeedsOCR(InvalidBook):
    def __init__(self, page_count):
        super().__init__("PDF 文字层缺失或乱码，需要 OCR")
        self.page_count = page_count


def from_ocr(items, page_count):
    """Build a separate canonical text version, never fake page or glyph positions."""
    pages = [[] for _ in range(page_count)]
    size = 0
    for row in items:
        i = row.get("page_idx")
        if type(i) is not int or not 0 <= i < page_count:
            raise InvalidBook("OCR 返回的页码不完整")
        value = row.get("text") or row.get("table_body")
        if not isinstance(value, str) or not value.strip():
            continue
        text = value.strip().replace("\r\n", "\n").replace("\r", "\n")
        size += len(text) + 2
        if size > MAX_CHARS or "\x00" in text:
            raise InvalidBook()
        pages[i].append((text, row.get("text_level")))
    offsets, chapters, texts = [], [], []
    cursor = 0
    for blocks in pages:
        offsets.append(cursor)
        for j, (value, level) in enumerate(blocks):
            if j:
                cursor += 2
            if type(level) is int and 1 <= level <= 6 and len(value) <= 256:
                chapters.append(dict(start=cursor, title=value, level=level))
            cursor += len(value)
        texts.append("\n\n".join(value for value, _ in blocks))
        cursor += 1
    if not evaluate_pages(texts, min_chars_per_page=1).passed or cursor - 1 > MAX_CHARS:
        raise InvalidBook("OCR 结果未通过质量检查")
    return dict(text="\n".join(texts), pages=offsets, chapters=chapters)
