"""Isolated document parser. Input is bytes, never a user path."""

import io
import re
import sys
import json


def extract_word(data, limit):
    from docx import Document
    from docx.table import Table

    document = Document(io.BytesIO(data))
    lines, chapters = [], []
    size = 0

    def append(value, level=None):
        nonlocal size
        value = value.strip()
        if not value:
            return
        if lines:
            size += 1
        if size + len(value) > limit:
            raise ValueError("Word text too long")
        if level and len(value) <= 256:
            if len(chapters) >= 10000:
                raise ValueError("Too many headings")
            chapters.append(dict(start=size, level=level, title=value))
        lines.append(value)
        size += len(value)

    for block in document.iter_inner_content():
        if isinstance(block, Table):
            # Read each physical cell once, including horizontally merged cells.
            for row in block.rows:
                cells = []
                for cell in row._tr.tc_lst:
                    cells.append(" ".join(p.text for p in cell.p_lst))
                append("\t".join(cells))
        else:
            style = block.style
            name = style.name if style is not None else ""
            match = re.fullmatch(r"(?:heading|标题)\s*([1-9])", name or "", re.I)
            append(block.text, int(match[1]) if match else None)
    if not lines:
        raise ValueError("No readable Word text")
    return dict(text="\n".join(lines), pages=[], chapters=chapters)


def extract(data, fmt):
    import pymupdf

    pymupdf.TOOLS.mupdf_display_errors(False)
    pymupdf.TOOLS.mupdf_display_warnings(False)
    with pymupdf.open(
        stream=data, filetype=fmt, width=600, height=800, fontsize=12
    ) as doc:
        if (
            doc.needs_pass
            or not 0 < doc.page_count <= 3000
            or doc.is_pdf != (fmt == "pdf")
        ):
            raise ValueError("Unsupported document")
        toc = doc.get_toc()
        inferred = []
        if doc.is_pdf and not toc:
            # The parent supplies its own imported package root, never a book path.
            if __name__ == "__main__" and len(sys.argv) == 3:
                sys.path.insert(0, sys.argv[2])
            from ai_read_harness.rag.parsing.pdf_light import reading_headings
        pages = []
        texts = []
        offset = 0
        for page in doc:
            text = page.get_text("text", sort=True).replace("\x00", "\ufffd").rstrip()
            if doc.is_pdf and not toc and len(inferred) < 10000:
                for start, level, title in reading_headings(page, text):
                    inferred.append(
                        dict(start=offset + start, level=level, title=title)
                    )
                    if len(inferred) >= 10000:
                        break
            pages.append(offset)
            texts.append(text)
            offset += len(text) + 1
            if offset > 3_000_001:
                raise ValueError("Document too large")
        text = "\n".join(texts)
        if not text.strip() and not doc.is_pdf:
            raise ValueError("No text layer")
        chapters = [
            dict(level=level, title=title.replace("\x00", ""), start=pages[number - 1])
            for level, title, number in toc
            if level >= 1 and 1 <= number <= len(pages)
        ]
        return dict(text=text, pages=pages, chapters=chapters or inferred)


def bitmap(data, number):
    import base64
    import pymupdf

    pymupdf.TOOLS.mupdf_display_errors(False)
    pymupdf.TOOLS.mupdf_display_warnings(False)
    with pymupdf.open(stream=data, filetype="pdf") as doc:
        page = doc[number]
        w, h = page.rect.width, page.rect.height
        image = page.get_pixmap(
            matrix=pymupdf.Matrix(1600 / max(w, h), 1600 / max(w, h))
        )
        text = page.get_text("text", sort=True).replace("\x00", "\ufffd").rstrip()
        boxes = []
        cursor = 0
        for block in page.get_text("rawdict", sort=True, flags=pymupdf.TEXTFLAGS_TEXT)[
            "blocks"
        ]:
            for line in block.get("lines", []):
                for span in line["spans"]:
                    for char in span["chars"]:
                        if char["c"].isspace():
                            continue
                        while cursor < len(text) and text[cursor].isspace():
                            cursor += 1
                        if (
                            not text.startswith(char["c"], cursor)
                            or len(boxes) >= 15000
                        ):
                            cursor = -1
                            break
                        x, y, r, b = pymupdf.Rect(char["bbox"]) * page.rotation_matrix
                        boxes.append(
                            [
                                cursor,
                                round(x / w, 6),
                                round(y / h, 6),
                                round((r - x) / w, 6),
                                round((b - y) / h, 6),
                            ]
                        )
                        cursor += 1
                    if cursor < 0:
                        break
                if cursor < 0:
                    break
            if cursor < 0:
                break
        if cursor < 0 or text[cursor:].strip():
            boxes = []
        return dict(
            image=base64.b64encode(image.tobytes("png")).decode(),
            text=text,
            boxes=boxes,
        )


if __name__ == "__main__":
    if sys.platform == "linux":
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (1024**3, 1024**3))
        resource.setrlimit(resource.RLIMIT_CPU, (40, 45))

    try:
        data = sys.stdin.buffer.read()
        if sys.argv[1] == "page":
            result = bitmap(data, int(sys.argv[2]))
        elif sys.argv[1] == "docx":
            result = extract_word(data, int(sys.argv[3]))
        else:
            result = extract(data, sys.argv[1])
    except ImportError:
        sys.exit(78)
    sys.stdout.buffer.write(json.dumps(result, ensure_ascii=False).encode())
