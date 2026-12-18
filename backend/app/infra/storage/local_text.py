"""Atomic writes for worker-local UTF-8 text exports."""

from pathlib import Path
from tempfile import NamedTemporaryFile


def write_text_atomically(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as temporary:
        temporary_path = Path(temporary.name)
        try:
            temporary.write(text.encode("utf-8"))
            temporary.close()
            temporary_path.replace(path)
        finally:
            temporary.close()
            temporary_path.unlink(missing_ok=True)
