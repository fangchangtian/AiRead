from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal, Protocol, runtime_checkable
from uuid import UUID

from ai_read_harness.models import InputTokenCount, ModelUsage
from ai_read_harness.context.budget import TokenUsage
from app.core.exceptions import ApplicationError, DependencyUnavailable
from app.modules.reading.citations import EvidenceTable
from app.modules.reading.retrieval import HybridSearchResult
from app.modules.reading.state import CompletedTurn

History = tuple[CompletedTurn, ...]
Retrieve = Callable[[str, str, str], Awaitable[HybridSearchResult]]
Rewrite = Callable[[str, History], Awaitable[str]]
REWRITE_OUTPUT_TOKENS = 512
ANSWER_OUTPUT_TOKENS = 2048


class ReadingModelUnavailable(DependencyUnavailable):
    code = "READING_MODEL_UNAVAILABLE"
    message = "阅读模型暂不可用，请稍后重试"


class ReadingModelInvalidOutput(ApplicationError):
    status_code = 502
    code = "READING_MODEL_INVALID_OUTPUT"
    message = "阅读模型未返回有效结果，请使用相同轮次 ID 重试"

    def __init__(self, message: str | None = None, *, details: dict[str, Any] | None = None,
                 usage: ModelUsage | None = None) -> None:
        self.usage = usage
        super().__init__(message, details=details)


class ReadingChat(Protocol):
    async def complete(
        self, system: str, user: str, *, stage: str, timeout: float,
        max_tokens: int, json_object: bool = False,
    ) -> str: ...


@runtime_checkable
class BudgetedReadingChat(ReadingChat, Protocol):
    def context_window_tokens(self) -> int | None: ...

    def count_input_tokens(
        self, system: str, user: str, *, max_tokens: int, json_object: bool,
    ) -> InputTokenCount: ...


@dataclass(frozen=True, slots=True)
class ReadingCompletion:
    text: str
    usage: ModelUsage | None


@runtime_checkable
class MeteredReadingChat(BudgetedReadingChat, Protocol):
    def output_limit_tokens(self) -> int | None: ...

    async def complete_with_usage(
        self, system: str, user: str, *, stage: str, timeout: float,
        max_tokens: int, json_object: bool = False,
    ) -> ReadingCompletion: ...


class ReadingTurnTimeout(DependencyUnavailable):
    code = "READING_TURN_TIMEOUT"
    message = "阅读问答超时，请使用相同轮次 ID 重试"


@dataclass(frozen=True)
class AnswerDraft:
    evidence_id: UUID
    text: str
    citation_numbers: tuple[str, ...] = ()
    insufficient_reason: Literal["no_evidence", "evidence_over_budget", "unsupported"] | None = None
    answer_format: Literal["markdown"] | None = None


Generate = Callable[[str, History, EvidenceTable], Awaitable[AnswerDraft]]
FinalizeAnswer = Callable[
    [str, History, EvidenceTable, Generate, TokenUsage], Awaitable[tuple[EvidenceTable, AnswerDraft]],
]


@dataclass(frozen=True, slots=True)
class EvidenceSeed:
    evidence: EvidenceTable
    query: str | None


LoadEvidence = Callable[[], Awaitable[EvidenceSeed]]
SupplementEvidence = Callable[[str, History, LoadEvidence, TokenUsage], Awaitable[EvidenceTable]]
