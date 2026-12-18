from importlib import import_module

import pytest


@pytest.mark.parametrize("module", [
    "agent",
    "agent.config",
    "agent.dependencies",
    "agent.execution",
    "agent.result",
    "agent.stopping",
    "agent.runner",
    "agent.state",
    "agent.edges",
    "agent.edges.routing",
    "agent.nodes",
    "agent.nodes.commit_turn",
    "agent.nodes.model_node",
    "agent.nodes.tool_node",
    "agent.strategies",
    "agent.strategies.react",
])
def test_agent_module_imports(module):
    import_module(f"ai_read_harness.{module}")
