from importlib import import_module

import pytest


@pytest.mark.parametrize("module", [
    "agent",
    "agent.config",
    "agent.dependencies",
    "agent.progress",
    "agent.execution",
    "agent.result",
    "agent.stopping",
    "agent.runner",
    "agent.state",
    "agent.graph",
    "agent.strategies",
    "agent.strategies.react",
    "agent.strategies.react.graph",
    "agent.strategies.react.routing",
    "agent.strategies.react.nodes",
    "agent.strategies.react.nodes.commit_turn",
    "agent.strategies.react.nodes.model_node",
    "agent.strategies.react.nodes.tool_node",
])
def test_agent_module_imports(module):
    import_module(f"ai_read_harness.{module}")
