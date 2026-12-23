import ast
from importlib.util import resolve_name
from pathlib import Path


def test_agent_contract_dependencies():
    package = Path(__file__).resolve().parents[2] / "packages/harness/ai_read_harness/agent"
    allowed = {
        "input":{"contracts","context"},
        "context": {
            "context", "agent.state", "agent.input", "agent.config", "agent.stopping", "agent.progress",
            "models", "run", "tools", "exceptions", "contracts.canonical_json", "contracts.same_contracts",
        },
        "identity":{"context","models","contracts","tools","agent.input","agent.config","agent.state","agent.context"},
        "config": {"models.settings","checkpoints", "contracts", "tools"},
        "dependencies": {"agent.context", "agent.progress", "agent.receipts.RequestReceipts", "models", "tools", "context"},
        "receipts": {"agent.config.PolicyIdentity", "checkpoints", "context.recovery", "contracts.JSONObject", "models.ModelRequest"},
        "execution": {"checkpoints", "contracts", "models", "run", "tools"},
        "stopping": {"agent.config", "context", "exceptions", "models"},
        "state": {"agent.stopping", "models", "contracts", "tools.identity", "checkpoints"},
        "result": {"agent.state", "agent.stopping", "contracts"},
    }
    for module, dependencies in allowed.items():
        source = (package / f"{module}.py").read_text(encoding="utf-8")
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.ImportFrom):
                base = resolve_name("." * node.level + (node.module or ""), "ai_read_harness.agent")
                names = [f"{base}.{item.name}" for item in node.names]
            elif isinstance(node, ast.Import):
                names = [item.name for item in node.names]
            else:
                continue
            for name in names:
                if name.startswith("ai_read_harness."):
                    path = name.removeprefix("ai_read_harness.")
                    assert any(path == dep or path.startswith(dep + ".") for dep in dependencies), (
                        f"{module}.py:{node.lineno} imports {name}"
                    )


def test_harness_never_imports_app():
    package = Path(__file__).resolve().parents[2] / "packages/harness/ai_read_harness"
    modules = list(package.rglob("*.py"))
    assert modules
    violations = []
    for module in modules:
        for node in ast.walk(ast.parse(module.read_text(encoding="utf-8"), filename=str(module))):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and not node.level:
                names = [node.module or ""]
            else:
                continue
            if any(name.split(".")[0] == "app" for name in names):
                violations.append(f"{module.relative_to(package)}:{node.lineno}")
    assert not violations


def test_harness_module_dependency_boundaries():
    package = Path(__file__).resolve().parents[2] / "packages/harness/ai_read_harness"
    forbidden = {"context": {"agent", "runtime"}, "tools": {"agent", "runtime", "context"}}
    forbidden.update({
        "agent": {"runtime", "scheduler", "storage"},
        "run": {"runtime", "scheduler", "storage", "agent"},
        "scheduler": {"agent"},
    })
    allowed = {
        "contracts": {"contracts"},
        "models": {"models", "contracts", "exceptions"},
        "workflows": {"workflows", "run", "checkpoints", "contracts"},
    }
    violations = []
    for area in (*forbidden, *allowed):
        for path in (package / area).rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Import):
                    names = [item.name for item in node.names]
                elif isinstance(node, ast.ImportFrom):
                    base = path.relative_to(package.parent).parts[:-node.level] if node.level else ()
                    names = [".".join((*base, *filter(None, (node.module, item.name)))) for item in node.names]
                else:
                    continue
                for name in names:
                    if not name.startswith("ai_read_harness."):
                        continue
                    dependency = name.split(".")[1]
                    if dependency in forbidden.get(area, ()) or (area in allowed and dependency not in allowed[area]):
                        violations.append(f"{path.name}:{node.lineno} imports {name}")
    assert not violations

def test_workflow_and_runtime_import_without_agent():
    import subprocess
    import sys

    root = Path(__file__).resolve().parents[2] / "packages/harness"
    subprocess.run(
        [sys.executable, "-B", "-c", """
import sys
from ai_read_harness.workflows import Workflow, WorkflowContext
from ai_read_harness.runtime import Runtime
from ai_read_harness.run.control import ExecutionControl

assert ExecutionControl in WorkflowContext.__mro__
assert "ai_read_harness.middleware" not in sys.modules
assert not any(name == "ai_read_harness.agent" or name.startswith("ai_read_harness.agent.")
               for name in sys.modules)
"""],
        cwd=root,
        check=True,
    )
