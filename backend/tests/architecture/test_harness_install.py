"""Exercise only the public API from an installed wheel outside the repository."""

import shutil
import subprocess
import sys
from pathlib import Path


PACKAGE = Path(__file__).resolve().parents[2] / "packages" / "harness"


def test_installed_harness_direct_execution(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    shutil.copyfile(PACKAGE / "pyproject.toml", source / "pyproject.toml")
    shutil.copytree(
        PACKAGE / "ai_read_harness",
        source / "ai_read_harness",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )

    def run(*args):
        result = subprocess.run(
            # Ignore PYTHONPATH and the working directory while allowing declared
            # third-party dependencies installed in the interpreter's user site.
            [sys.executable, "-E", "-P", "-B", *args],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=90,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout.strip()

    pip = ("-m", "pip", "--isolated", "--disable-pip-version-check")
    offline = ("--no-index", "--no-deps", "--no-cache-dir")
    run(*pip, "wheel", *offline, "--no-build-isolation", str(source))
    (wheel,) = tmp_path.glob("ai_read_harness-*.whl")
    run(*pip, "install", *offline, "--no-compile", "--target", "installed", wheel.name)
    installed = tmp_path / "installed"
    scripts = Path("ai_read_harness/storage/postgres/migrations")
    expected = list((source / scripts).glob("*.sql"))
    assert expected
    for script in expected:
        assert (installed / scripts / script.name).read_bytes() == script.read_bytes()
    (metadata,) = installed.glob("ai_read_harness-*.dist-info/METADATA")
    requirements = [
        line
        for line in metadata.read_text(encoding="utf-8").splitlines()
        if line.startswith("Requires-Dist: psycopg")
    ]
    assert len(requirements) == 2
    assert all("extra ==" in line and "postgres" in line for line in requirements)
    for example, args, output in (
        ("direct_workflow.py", (), "words=3"),
        ("direct_agent.py", (), "words=3"),
        ("direct_agent.py", ("--text", "one two three four"), "words=4"),
        ("direct_agent.py", ("--max-steps", "1"), "stopped=AGENT_STEP_LIMIT steps=1"),
    ):
        shutil.copyfile(PACKAGE / "examples" / example, tmp_path / example)
        assert (
            run(
                "-c",
                """
import runpy, sys
from pathlib import Path
root = Path("installed").resolve()
sys.path.insert(0, str(root))
sys.modules["psycopg"] = sys.modules["psycopg_pool"] = None
sys.argv.pop(0)
runpy.run_path(sys.argv[0], run_name="__main__")
modules = dict(sys.modules)
assert "ai_read_harness" in modules
for name, module in modules.items():
    if name == "ai_read_harness" or name.startswith("ai_read_harness."):
        assert Path(module.__file__).resolve().is_relative_to(root), name
    assert name.split('.')[0] not in {"app", "pytest"}, name
assert "ai_read_harness.middleware" not in modules
if sys.argv[0] == "direct_workflow.py":
    assert "ai_read_harness.agent" not in modules
else:
    assert "ai_read_harness.agent.strategies.react.graph" in modules
    assert "ai_read_harness.agent.checkpoint" in modules
    assert "langgraph.graph" in modules
""",
                example,
                *args,
            )
            == output
        )
