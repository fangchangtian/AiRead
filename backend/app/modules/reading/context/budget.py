"""Apply Harness token limits to the reading model's actual request format."""

import asyncio
from dataclasses import dataclass
from typing import Never

from ai_read_harness.context.budget import TokenUsage, input_token_limit, preflight_budget, remaining_run_tokens
from ai_read_harness.models import InputTokenCount, ModelUsage
from app.core.logging import get_logger
from app.modules.reading.context.providers import reading_scope
from app.modules.reading.context.strategy import ReadingSelectionBudget
from app.modules.reading.contracts import (
    BudgetedReadingChat, MeteredReadingChat, ReadingChat, ReadingModelInvalidOutput, ReadingModelUnavailable,
    ReadingTurnTimeout,
)

logger = get_logger(__name__)


class ReadingBudgetRejected(ReadingModelInvalidOutput):
    """A correction cannot repair a budget rejection."""


def _reject(stage: str, reason: str) -> Never:
    scope = reading_scope.get()
    logger.info("reading_token_budget_rejected", stage=stage, reason=reason, run_id=scope.run_id if scope else None)
    raise ReadingBudgetRejected()


@dataclass(frozen=True, slots=True)
class ReadingModelBudget:
    model: ReadingChat
    max_total_tokens: int | None
    shares: tuple[int, int, int]

    def _remaining(self, usage: TokenUsage, stage: str) -> int | None:
        if self.max_total_tokens is not None:
            if not isinstance(self.model, MeteredReadingChat) or self.model.context_window_tokens() is None:
                _reject(stage, "READING_TOKEN_BUDGET_UNCONFIGURED")
            if usage.unknown_calls:
                _reject(stage, "AGENT_USAGE_UNKNOWN")
        return remaining_run_tokens(self.max_total_tokens, usage.reported_tokens)

    def selection(
        self, system: str, usage: TokenUsage, *, stage: str, max_tokens: int, json_object: bool = False,
    ) -> ReadingSelectionBudget | None:
        remaining = self._remaining(usage, stage)
        model = self.model
        if not isinstance(model, BudgetedReadingChat) or (window := model.context_window_tokens()) is None:
            return None
        if remaining is not None and remaining < max_tokens:
            _reject(stage, "AGENT_TOKEN_BUDGET")
        output_limit = model.output_limit_tokens() if isinstance(model, MeteredReadingChat) else None
        if output_limit is not None and max_tokens > output_limit:
            _reject(stage, "TOKEN_LIMIT_EXCEEDED")

        def measure(payload: str) -> InputTokenCount:
            return model.count_input_tokens(system, payload, max_tokens=max_tokens, json_object=json_object)

        return ReadingSelectionBudget(
            input_token_limit(window, max_tokens, remaining), lambda payload: measure(payload).tokens, self.shares, measure,
        )

    async def complete(
        self, system: str, payload: str, usage: TokenUsage, *,
        stage: str, timeout: float, max_tokens: int, json_object: bool = False,
    ) -> str:
        remaining = self._remaining(usage, stage)
        model = self.model
        metered = isinstance(model, MeteredReadingChat)
        count = None
        if isinstance(model, BudgetedReadingChat) and (window := model.context_window_tokens()) is not None:
            count = model.count_input_tokens(system, payload, max_tokens=max_tokens, json_object=json_object)
            check = preflight_budget(
                count, window=window, reserve=max_tokens, remaining_tokens=remaining,
                max_output_tokens=model.output_limit_tokens() if metered else None,
            )
            if check.rejection is not None:
                _reject(stage, check.rejection)

        if not metered:
            return await model.complete(
                system, payload, stage=stage, timeout=timeout, max_tokens=max_tokens, json_object=json_object,
            )

        reported: ModelUsage | None = None
        outcome = "unknown"
        try:
            reply = await model.complete_with_usage(
                system, payload, stage=stage, timeout=timeout, max_tokens=max_tokens, json_object=json_object,
            )
            reported, outcome = reply.usage, "ok"
        except ReadingModelInvalidOutput as error:
            reported, outcome = error.usage, "invalid_output"
            raise
        except ReadingTurnTimeout:
            outcome = "timeout"
            raise
        except ReadingModelUnavailable:
            outcome = "unavailable"
            raise
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        finally:
            total = usage.record(reported)
            scope = reading_scope.get()
            logger.info(
                "reading_token_usage", stage=stage, outcome=outcome, run_id=scope.run_id if scope else None,
                input_count=count.tokens if count else None, precision=count.precision if count else None,
                output_reserve=max_tokens, input_tokens=reported.input_tokens if reported else None,
                output_tokens=reported.output_tokens if reported else None, total_tokens=total,
                turn_reported_tokens=usage.reported_tokens, unknown_calls=usage.unknown_calls,
            )
        if self.max_total_tokens is not None:
            if total is None:
                _reject(stage, "AGENT_USAGE_UNKNOWN")
            if usage.reported_tokens > self.max_total_tokens:
                _reject(stage, "AGENT_TOKEN_BUDGET")
        return reply.text
