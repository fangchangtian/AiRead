import ast
import subprocess
import sys
from importlib.util import resolve_name
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2]
APP = BACKEND / "app"


def test_new_application_dependency_direction():
    allowed = {
        "main": {"bootstrap", "config", "shared"},
        "bootstrap": {
            "config",
            "shared",
            "infrastructure",
            "bootstrap",
            "books",
            "notes",
            "reading",
            "tasks",
        },
        "config": {"config"},
        "tasks": {"tasks", "shared"},
        "books": {"books", "shared", "tasks"},
        "notes": {"notes", "books", "shared"},
        "reading": {"reading", "books", "shared", "tasks"},
        "shared": {"shared"},
        "infrastructure": {"config", "shared", "infrastructure"},
    }
    for path in APP.rglob("*.py"):
        relative = path.relative_to(APP)
        layer = relative.parts[0] if len(relative.parts) > 1 else "main"
        assert layer in allowed, relative
        if layer == "main":
            assert path.name in {"main.py", "__init__.py"}, relative
        if layer == "bootstrap":
            assert path.stem in {
                "__init__",
                "api",
                "books",
                "guests",
                "migrate",
                "tasks",
            }, relative
        package = ".".join(path.parent.relative_to(BACKEND).parts)
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8-sig"))):
            if isinstance(node, ast.ImportFrom):
                base = resolve_name("." * node.level + (node.module or ""), package)
                imports = [f"{base}.{alias.name}" for alias in node.names]
            elif isinstance(node, ast.Import):
                imports = [alias.name for alias in node.names]
            else:
                continue
            for name in imports:
                parts = name.split(".")
                if parts[0] == "app" and len(parts) > 1:
                    if (
                        relative.as_posix() == "infrastructure/postgres/notes.py"
                        and name.startswith(
                            ("app.notes.models.", "app.notes.projection.")
                        )
                    ):
                        continue
                    if (
                        relative.as_posix() == "infrastructure/postgres/reading.py"
                        and name.startswith("app.reading.models.")
                    ):
                        continue
                    if (
                        relative.as_posix() == "infrastructure/postgres/books.py"
                        and name.startswith("app.books.models.")
                    ):
                        continue
                    if (
                        relative.as_posix() == "infrastructure/postgres/tasks.py"
                        and name.startswith(
                            ("app.tasks.models.", "app.tasks.repository.")
                        )
                    ):
                        continue
                    assert parts[1] in allowed[layer], (relative, name)
                if layer in {"shared", "config"}:
                    assert parts[0] != "ai_read_harness", (relative, name)


def test_asgi_import_is_inert():
    subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            """
import sys
import logging
handlers = list(logging.root.handlers)
import app.main
assert handlers == logging.root.handlers
for prefix in ("app.core", "app.gateway", "app.infra", "app.modules", "app.worker",
               "app.bootstrap.reading", "app.bootstrap.run_worker", "app.bootstrap.run_dispatch",
               "ai_read_harness","psycopg_pool"):
    assert prefix not in sys.modules, prefix
""",
        ],
        cwd=BACKEND,
        check=True,
        timeout=30,
    )
