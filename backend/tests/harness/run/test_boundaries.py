import asyncio

import pytest
from ai_read_harness import middleware
from ai_read_harness.agent import AgentUsage
from ai_read_harness.exceptions import ExecutionTimeoutError
from ai_read_harness.observability import telemetry
from ai_read_harness.run.context import RunContext
from ai_read_harness.run.exceptions import RunCancellationRequested, RunOwnershipLost


def test_observation_uses_agent_usage():
    from typing import get_type_hints

    assert get_type_hints(middleware.RunObservation)["usage"] == AgentUsage | None
    assert not hasattr(middleware, "AgentUsage")


@pytest.mark.parametrize(
    "fault,observed",
    [
        (RunOwnershipLost, "ownership_lost"),
        (RunCancellationRequested, "cancel_requested"),
        (ExecutionTimeoutError, "timed_out"),
        (TimeoutError, "failed"),
        (asyncio.CancelledError, "interrupted"),
    ],
)
async def test_attempt_observation_preserves_exception(monkeypatch, fault, observed):
    reports = []

    class Log:
        def info(self, name, **data):
            reports.append((name, data))

    monkeypatch.setattr(telemetry, "logger", Log())
    error = fault()
    with pytest.raises(fault) as ex:
        async with telemetry.run_telemetry(
            RunContext(run_id="local", attempt=2, deadline=None)
        ):
            raise error
    assert ex.value is error
    name, data = reports[0]
    assert name == "run_attempt_observed"
    assert (data["run_id"], data["attempt"], data["outcome"]) == ("local", 2, observed)
