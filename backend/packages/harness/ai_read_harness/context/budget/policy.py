from dataclasses import dataclass
from typing import Literal

from ai_read_harness.exceptions import ConfigurationError
from ai_read_harness.models import InputTokenCount, ModelAdapter, ModelRequest
from ai_read_harness.models.exceptions import ModelCapabilityError

BudgetRejection = Literal["TOKEN_LIMIT_EXCEEDED", "AGENT_TOKEN_BUDGET"]


@dataclass(frozen=True, slots=True)
class BudgetPreflight:
    input_count: InputTokenCount
    input_limit: int
    output_reserve: int
    applied_margin: int
    violations: tuple[str, ...]

    @property
    def fits(self):
        return not self.violations

    @property
    def rejection(self) -> BudgetRejection | None:
        if "CONTEXT_WINDOW" in self.violations:
            return "TOKEN_LIMIT_EXCEEDED"
        return "AGENT_TOKEN_BUDGET" if self.violations else None

    @property
    def optional_input_tokens(self) -> int:
        """Signed space remaining after encoding the required input."""
        return self.input_limit - self.input_count.tokens


def input_token_limit(
    window: int, reserve: int, remaining_tokens: int | None = None
) -> int:
    return (
        min(window, remaining_tokens) - reserve
        if remaining_tokens is not None
        else window - reserve
    )


def preflight_budget(
    count: InputTokenCount,
    *,
    window: int,
    reserve: int,
    remaining_tokens: int | None = None,
    max_output_tokens: int | None = None,
    estimated_margin: int = 0,
    usage_unknown: bool = False,
) -> BudgetPreflight:
    """Check a required or complete request without reserving or charging tokens."""
    margin = estimated_margin if count.precision == "estimated" else 0
    limit = input_token_limit(window, reserve, remaining_tokens) - margin
    required = count.tokens + reserve + margin
    violations = []
    if required > window or (
        max_output_tokens is not None and reserve > max_output_tokens
    ):
        violations.append("CONTEXT_WINDOW")
    if remaining_tokens is not None and (usage_unknown or required > remaining_tokens):
        violations.append("TOKEN_BUDGET")
    return BudgetPreflight(count, limit, reserve, margin, tuple(violations))


@dataclass(frozen=True, slots=True)
class ContextBudget:
    context_window: int
    max_output_tokens: int
    remaining_tokens: int | None
    estimated_margin: int = 0

    def __post_init__(self):
        if (
            self.context_window is None
            or not 0 < self.max_output_tokens < self.context_window
            or self.estimated_margin < 0
        ):
            raise ConfigurationError("Invalid model window, reserve or margin")

    def preflight(self, count):
        return preflight_budget(
            count,
            window=self.context_window,
            reserve=self.max_output_tokens,
            remaining_tokens=self.remaining_tokens,
            estimated_margin=self.estimated_margin,
        )


@dataclass(frozen=True, slots=True)
class ContextBudgetPolicy:
    estimated_margin: int = 0

    def build(self, call):
        caps = call.capabilities
        reserve = call.model_settings.max_output_tokens
        if caps.max_output_tokens is not None and reserve > caps.max_output_tokens:
            raise ModelCapabilityError("Output reserve exceeds model capability")
        return ContextBudget(
            caps.context_window,
            reserve,
            call.remaining_agent_tokens,
            self.estimated_margin,
        )


def request_budget_rejection(
    adapter: ModelAdapter,
    request: ModelRequest,
    *,
    remaining_tokens: int | None,
    usage_unknown: bool,
) -> BudgetRejection | None:
    caps = adapter.capabilities(request.model)
    if caps.context_window is None:
        raise ConfigurationError(
            "Agent execution requires a configured model context window"
        )
    if request.tools and caps.supports_tools is not True:
        raise ModelCapabilityError("This model is not configured for tool calls")
    return preflight_budget(
        adapter.count_input_tokens(request),
        window=caps.context_window,
        reserve=request.max_output_tokens,
        remaining_tokens=remaining_tokens,
        max_output_tokens=caps.max_output_tokens,
        usage_unknown=usage_unknown,
    ).rejection
