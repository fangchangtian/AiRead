from langgraph.runtime import Runtime

from ai_read_harness.agent.graph import AgentRuntimeContext
from ai_read_harness.agent.state import AgentState, TurnCommit, commit_turn_update
from ai_read_harness.observability.observer import emit


async def commit_turn(
    state: AgentState, runtime: Runtime[AgentRuntimeContext]
) -> TurnCommit:
    execution = runtime.context.execution
    await execution.ensure_active()
    emit("turn_committing", step=state["steps"])
    return commit_turn_update(state, run_id=execution.context.run_id)
