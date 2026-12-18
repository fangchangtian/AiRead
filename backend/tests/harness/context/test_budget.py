import pytest
from ai_read_harness.context.budget import (
    input_token_limit,
    preflight_budget,
    remaining_run_tokens,
    reported_token_total,
    request_budget_rejection,
)
from ai_read_harness.exceptions import ConfigurationError
from ai_read_harness.models import (
    InputTokenCount,
    ModelCapabilities,
    ModelMessage,
    ModelRequest,
    ModelUsage,
)


@pytest.mark.parametrize(
    ("window", "remaining_tokens", "count", "rejection"),
    [
        (100, None, 80, None),
        (100, None, 81, "TOKEN_LIMIT_EXCEEDED"),
        (100, 90, 70, None),
        (100, 90, 71, "AGENT_TOKEN_BUDGET"),
        (90, 100, 71, "TOKEN_LIMIT_EXCEEDED"),
        (100, 0, 0, "AGENT_TOKEN_BUDGET"),
    ],
)
def test_preflight_checks_window_and_remaining_run_tokens(
    window, remaining_tokens, count, rejection
):
    measurement = InputTokenCount(tokens=count, precision="exact")
    result = preflight_budget(
        measurement, window=window, reserve=20, remaining_tokens=remaining_tokens
    )

    assert result.input_count == measurement
    assert result.input_limit == input_token_limit(window, 20, remaining_tokens)
    assert result.optional_input_tokens == result.input_limit - count
    assert result.rejection == rejection


def test_safety_margin_only_reduces_the_estimated_window():
    estimated = InputTokenCount(tokens=76, precision="estimated")
    exact = InputTokenCount(tokens=76, precision="exact")

    assert (
        preflight_budget(
            estimated, window=100, reserve=20, estimated_margin=5
        ).rejection
        == "TOKEN_LIMIT_EXCEEDED"
    )
    assert (
        preflight_budget(
            exact, window=100, reserve=20, estimated_margin=5
        ).optional_input_tokens
        == 4
    )
    assert (
        preflight_budget(
            estimated,
            window=100,
            reserve=20,
            remaining_tokens=80,
            estimated_margin=5,
        ).input_limit
        == 55
    )


def test_output_limit_and_unreported_usage_are_checked_independently():
    count = InputTokenCount(tokens=30, precision="exact")

    assert (
        preflight_budget(count, window=100, reserve=21, max_output_tokens=20).rejection
        == "TOKEN_LIMIT_EXCEEDED"
    )
    assert (
        preflight_budget(count, window=100, reserve=20, usage_unknown=True).rejection
        is None
    )
    assert (
        preflight_budget(
            count,
            window=100,
            reserve=20,
            remaining_tokens=100,
            usage_unknown=True,
        ).rejection
        == "AGENT_TOKEN_BUDGET"
    )


def test_request_budget_requires_a_known_model_window_before_counting():
    class UnconfiguredModel:
        def capabilities(self, model):
            return ModelCapabilities()

    request = ModelRequest(
        model="fake",
        messages=(ModelMessage(role="user", content="问题"),),
        max_output_tokens=20,
    )

    with pytest.raises(ConfigurationError, match="configured model context window"):
        request_budget_rejection(
            UnconfiguredModel(), request, remaining_tokens=None, usage_unknown=False
        )


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        (None, None),
        (ModelUsage(input_tokens=10), None),
        (ModelUsage(input_tokens=10, output_tokens=2), 12),
        (ModelUsage(total_tokens=0), 0),
    ],
)
def test_reported_usage_distinguishes_missing_and_zero(usage, expected):
    assert reported_token_total(usage) == expected
    assert remaining_run_tokens(None, 10) is None
    assert remaining_run_tokens(8, 10) == -2
