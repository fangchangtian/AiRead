from dataclasses import dataclass
from typing import Literal, TypedDict
from uuid import UUID

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from psycopg import Error as PostgresError
from psycopg_pool import PoolClosed, PoolTimeout
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ai_read_harness.exceptions import CheckpointError
from ai_read_harness.threads import thread_key
from app.core.exceptions import DependencyUnavailable
from app.core.logging import get_logger
from app.modules.reading.citations import Citation, CitationCheck
from app.modules.reading.position import ReadingAnchor

STATE_VERSION = 1
logger = get_logger(__name__)
_CHECKPOINT_BACKEND_ERRORS = (PostgresError, PoolClosed, PoolTimeout, OSError)


class CompletedTurn(BaseModel):
    model_config = ConfigDict(frozen=True)

    turn_id: UUID
    question: str
    answer: str
    answer_format: Literal["markdown"] | None = Field(default=None, exclude_if=lambda value: value is None)
    citation_check: CitationCheck
    evidence_count: int
    candidates: tuple[Citation, ...] | None = Field(default=None, exclude_if=lambda value: value is None)
    status: Literal["completed"] = "completed"
    reading_anchor: ReadingAnchor | None = Field(default=None, exclude_if=lambda value: value is None)


class ReadingState(TypedDict, total=False):
    version: int
    turns: list[dict]


@dataclass(frozen=True)
class ReadingSnapshot:
    session_id: UUID
    checkpoint_id: str | None
    turns: tuple[CompletedTurn, ...]


class ReadingStateUnavailable(DependencyUnavailable, CheckpointError):
    code = "READING_STATE_UNAVAILABLE"
    message = "阅读会话状态无法读取"


class ReadingStateWriteFailed(DependencyUnavailable, CheckpointError):
    code = "READING_STATE_WRITE_FAILED"
    message = "阅读会话状态暂时无法保存，请使用相同轮次 ID 重试"


class ReadingCheckpoints:
    def __init__(self, checkpointer: BaseCheckpointSaver) -> None:
        builder = StateGraph(ReadingState)
        builder.add_node("commit_turn", lambda state: state)
        builder.add_edge(START, "commit_turn")
        builder.add_edge("commit_turn", END)
        self._graph = builder.compile(checkpointer=checkpointer)

    @staticmethod
    def _config(session_id: UUID, checkpoint_id: str | None = None) -> RunnableConfig:
        configurable = {"thread_id": thread_key("reading", session_id)}
        if checkpoint_id is not None:
            configurable["checkpoint_id"] = checkpoint_id
        return {"configurable": configurable}

    async def read(self, session_id: UUID) -> tuple[CompletedTurn, ...]:
        return (await self.load(session_id)).turns

    async def load(self, session_id: UUID, checkpoint_id: str | None = None) -> ReadingSnapshot:
        try:
            snapshot = await self._graph.aget_state(self._config(session_id, checkpoint_id))
            state = snapshot.values
            if not state:
                if checkpoint_id is not None:
                    raise ReadingStateUnavailable()
                return ReadingSnapshot(session_id, None, ())
            if state.get("version") != STATE_VERSION or not isinstance(state.get("turns"), list):
                raise ReadingStateUnavailable()
            saved_id = snapshot.config.get("configurable", {}).get("checkpoint_id")
            if not isinstance(saved_id, str) or (checkpoint_id is not None and saved_id != checkpoint_id):
                raise ReadingStateUnavailable()
            return ReadingSnapshot(session_id, saved_id, tuple(CompletedTurn.model_validate(turn) for turn in state["turns"]))
        except (ValidationError, *_CHECKPOINT_BACKEND_ERRORS) as error:
            logger.warning("reading_checkpoint_failed", stage="checkpoint_read",
                           error_code=ReadingStateUnavailable.code, error_type=type(error).__name__)
            raise ReadingStateUnavailable() from error
        except ReadingStateUnavailable:
            logger.warning("reading_checkpoint_failed", stage="checkpoint_read",
                           error_code=ReadingStateUnavailable.code)
            raise

    async def save(self, session_id: UUID, turns: tuple[CompletedTurn, ...]) -> None:
        try:
            await self._graph.aupdate_state(
                self._config(session_id),
                {"version": STATE_VERSION, "turns": [turn.model_dump(mode="json") for turn in turns]},
                as_node="commit_turn",
            )
        except _CHECKPOINT_BACKEND_ERRORS as error:
            logger.warning("reading_checkpoint_failed", stage="checkpoint_write",
                           error_code=ReadingStateWriteFailed.code, error_type=type(error).__name__)
            raise ReadingStateWriteFailed() from error
