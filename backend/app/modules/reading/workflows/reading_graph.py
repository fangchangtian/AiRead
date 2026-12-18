"""Persist the evidence and validated answer for one reading Run."""

from collections.abc import Awaitable, Callable
from typing import TypedDict

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from pydantic import TypeAdapter, ValidationError

from ai_read_harness.checkpoints.state import InvalidCheckpoint
from ai_read_harness.context.budget import TokenUsage
from app.modules.books.exceptions import BookNotReady
from app.modules.books.schemas import document_revision
from app.modules.reading.citations import EvidenceTable
from app.modules.reading.context.providers import ReadingScope
from app.modules.reading.state import CompletedTurn

_EVIDENCE = TypeAdapter(EvidenceTable)


class ReadingRunState(TypedDict, total=False):
    revision: str
    evidence: dict
    reported_tokens: int
    unknown_calls: int
    turn: dict


async def run_reading_graph(
    scope: ReadingScope,
    saver: BaseCheckpointSaver,
    collect_evidence: Callable[[TokenUsage], Awaitable[EvidenceTable]],
    generate_turn: Callable[[EvidenceTable, TokenUsage], Awaitable[CompletedTurn]],
) -> CompletedTurn:
    async def prepare_evidence(_: ReadingRunState):
        usage = TokenUsage()
        evidence = await collect_evidence(usage)
        return {
            "evidence": _EVIDENCE.dump_python(evidence, mode="json"),
            "reported_tokens": usage.reported_tokens,
            "unknown_calls": usage.unknown_calls,
        }

    async def answer(state: ReadingRunState):
        try:
            evidence = _EVIDENCE.validate_python(state["evidence"])
            usage = TokenUsage(state["reported_tokens"], state["unknown_calls"])
        except (KeyError, ValidationError) as error:
            raise InvalidCheckpoint("Invalid reading Run evidence") from error
        turn = await generate_turn(evidence, usage)
        return {"turn": turn.model_dump(mode="json")}

    builder = StateGraph(ReadingRunState)
    builder.add_node("prepare_evidence", prepare_evidence)
    builder.add_node("answer", answer)
    builder.add_edge(START, "prepare_evidence")
    builder.add_edge("prepare_evidence", "answer")
    builder.add_edge("answer", END)
    graph = builder.compile(checkpointer=saver, name="reading-run")

    config = {"configurable": {"thread_id": f"reading-run:{scope.run_id}"}}
    revision = document_revision(scope.index_version)
    snapshot = await graph.aget_state(config)
    state = snapshot.values
    if state and state.get("revision") != revision:
        raise BookNotReady("书籍索引已变更，请重新检索")
    if snapshot.next or snapshot.created_at is None:
        initial = {"revision": revision} if snapshot.created_at is None else None
        state = await graph.ainvoke(initial, config, durability="sync")
    try:
        return CompletedTurn.model_validate(state["turn"])
    except (KeyError, ValidationError) as error:
        raise InvalidCheckpoint("Invalid reading Run answer") from error
