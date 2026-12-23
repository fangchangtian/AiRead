from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from app.tasks.models import (
    DeliveryStatus as D,
    SubmissionStatus as S,
    Task,
    TaskRequest,
)
from app.tasks.status import task_status
from ai_read_harness.agent.result import AgentStopped, AgentUsage
from ai_read_harness.agent.stopping import AgentStopReason
from ai_read_harness.checkpoints import WorkflowIdentity
from ai_read_harness.run.lifecycle import RunStatus
from ai_read_harness.run.models import RunRecord, RunDispatchMode
from ai_read_harness.run.result import RunFailure

NOW = datetime.now(UTC)
IDENTITY = WorkflowIdentity(name="echo", version="1")
REQUEST = TaskRequest(
    user_id="u", task_type="echo", idempotency_key="k", input={"a": 1, "b": 2}
)
STOP = AgentStopped(
    reason=AgentStopReason.STEP_LIMIT,
    usage=AgentUsage(steps=1, reported_tokens=10, unknown_usage_steps=0),
)


def task(submission=S.SUBMITTED, delivery=D.PENDING, **kwargs):
    return Task(
        **REQUEST.model_dump(),
        task_id="t",
        run_id="r",
        workflow_identity=IDENTITY,
        input_digest=REQUEST.digest(),
        created_at=NOW,
        updated_at=NOW,
        submission_status=submission,
        delivery_status=delivery,
        **kwargs,
    )


def run(status):
    state = RunStatus(status)
    started = state is not RunStatus.QUEUED
    return RunRecord(
        run_id="r",
        workflow=IDENTITY,
        status=state,
        last_attempt=int(started),
        dispatch_mode=RunDispatchMode.SCHEDULED,
        output_codec_version="1",
        created_at=NOW,
        started_at=NOW if started else None,
        ended_at=NOW + timedelta(seconds=1) if state.terminal else None,
        effective_timeout_seconds=1.0 if state is RunStatus.TIMED_OUT else None,
        deadline_at=NOW + timedelta(seconds=1)
        if state is RunStatus.TIMED_OUT
        else None,
        cancel_requested_at=NOW if state is RunStatus.CANCELLED else None,
        failure=RunFailure.workflow_failed() if state is RunStatus.FAILED else None,
    )


def test_request_identity():
    original = task()
    assert original.matches(REQUEST.model_copy(update={"input": {"b": 2, "a": 1}}))
    for update in (
        {"user_id": "other"},
        {"task_type": "other"},
        {"idempotency_key": "other"},
        {"input": {"a": True, "b": 2}},
    ):
        assert not original.matches(REQUEST.model_copy(update=update))
    original.input["a"] = 3
    assert not original.matches(REQUEST)
    with pytest.raises(ValidationError):
        Task.model_validate_json(original.model_dump_json())


@pytest.mark.parametrize(
    "record,snapshot,expected",
    [
        (task(S.PENDING), None, "queued"),
        (task(S.PENDING, cancel_requested_at=NOW), None, "cancelling"),
        (task(S.CANCELLED, D.SKIPPED, cancel_requested_at=NOW), None, "cancelled"),
        (task(S.BLOCKED, error_code="CONFLICT"), None, "failed"),
        (task(cancel_requested_at=NOW), run("running"), "cancelling"),
        (task(cancel_requested_at=NOW), run("completed"), "finalizing"),
        (
            task(delivery=D.DELIVERED, result={"answer": "ok"}, delivered_at=NOW),
            run("completed"),
            "succeeded",
        ),
        (task(delivery=D.SKIPPED, stopped=STOP), run("completed"), "stopped"),
        (
            task(delivery=D.BLOCKED, error_code="INVALID_OUTPUT"),
            run("completed"),
            "failed",
        ),
        *(
            (task(), run(status), status)
            for status in ("queued", "running", "failed", "cancelled", "timed_out")
        ),
    ],
)
def test_projection(record, snapshot, expected):
    assert (
        task_status(Task.model_validate_json(record.model_dump_json()), snapshot)
        == expected
    )


@pytest.mark.parametrize(
    "record,snapshot",
    [
        (task(), None),
        (task(S.PENDING), run("queued")),
        (task(), run("queued").model_copy(update={"run_id": "another"})),
        (
            task(),
            run("queued").model_copy(
                update={"workflow": WorkflowIdentity(name="echo", version="2")}
            ),
        ),
        (
            task(),
            run("queued").model_copy(update={"dispatch_mode": RunDispatchMode.DIRECT}),
        ),
        (task(delivery=D.SKIPPED), run("completed")),
        (task(delivery=D.SKIPPED, stopped=STOP), run("failed")),
        (task(delivery=D.DELIVERED, result={}, delivered_at=NOW), run("running")),
    ],
)
def test_unverified_or_inconsistent_run(record, snapshot):
    with pytest.raises(ValueError):
        task_status(record, snapshot)


@pytest.mark.parametrize(
    "changes",
    [
        {"task_id": "r"},
        {"submission_status": S.BLOCKED},
        {"submission_status": S.CANCELLED},
        {"result": {}},
        {"delivery_status": D.DELIVERED},
        {"stopped": STOP},
        {"cancel_requested_at": NOW - timedelta(seconds=1)},
    ],
)
def test_invalid_snapshots(changes):
    with pytest.raises(ValidationError):
        Task.model_validate({**task().model_dump(), **changes})
