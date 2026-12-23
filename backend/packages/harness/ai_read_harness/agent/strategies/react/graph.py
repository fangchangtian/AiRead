from langgraph.graph import END, START, StateGraph

from ai_read_harness.agent.graph import AgentRuntimeContext, GraphDefinition
from ai_read_harness.agent.identity import GraphIdentity
from ai_read_harness.agent.state import AgentState

from .evidence import validate_tools
from .nodes.commit_turn import commit_turn
from .nodes.model_node import model_node
from .nodes.tool_node import tool_node
from .routing import route_model, validate_branch, validate_position


def build_graph() -> StateGraph:
    graph = StateGraph(AgentState, context_schema=AgentRuntimeContext)
    graph.add_node("model", model_node)
    graph.add_node("tool", tool_node)
    graph.add_node("commit_turn", commit_turn)
    graph.add_edge(START, "model")
    # Decision and dispatch are separate supersteps. A synchronous checkpointer
    # must acknowledge the decision before any tool task starts on durable runs.
    graph.add_conditional_edges("model", route_model, ["tool", END])
    graph.add_edge("tool", "commit_turn")
    graph.add_edge("commit_turn", "model")
    return graph


REACT = GraphDefinition(
    identity=GraphIdentity(name="react", version="1"),
    build=build_graph,
    validate_position=validate_position,
    validate_tools=validate_tools,
    validate_branch=validate_branch,
)
