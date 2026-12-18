from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from pydantic import ValidationError

from ai_read_harness.tools.identity import tool_execution_id
from ai_read_harness.tools.execution import (
    ToolAttemptStatus as A,
    ToolExecution,
    ToolExecutionAttempt,
    ToolExecutionRecord,
    ToolExecutionStatus as E,
)
from ai_read_harness.tools.policies import RetryPolicy as Policy

NOW = datetime(2026, 12, 14, tzinfo=timezone.utc)
BEFORE = NOW - timedelta(seconds=1)
RUN = "local-run"


def record(**changes):
    fields = dict(run_id=RUN, tool_name="search_web", call_id="reading-web-search",
                  arguments={"n": 0}, idempotency_key=f"{RUN}:reading-web-search", created_at=NOW)
    return ToolExecutionRecord(**(fields | changes))


def running(policy=Policy.NEVER):
    return ToolExecution(record=record(retry_policy=policy)).start(run_attempt=1, at=NOW)


def finish(call, status, **kwargs):
    data = dict(attempt_id=call.latest.attempt_id, run_attempt=call.latest.run_attempt, at=NOW)
    return call.settle(status=status, **(data | kwargs))


def test_identity_scoped_to_run_and_intent():
    call = record()
    assert call.same_intent(record())
    assert not call.same_intent(record(run_id="other-run"))
    assert not call.same_intent(record(arguments={"n": False}))
    assert not call.same_intent(record(retry_policy=Policy.SAFE))
    assert not call.same_intent(record(idempotency_key="other"))
    assert not call.same_intent(record(tool_name="other"))


def test_agent_identity_round_trip():
    call = record(call_id=tool_execution_id(str(RUN), 2, 0), step=2, index=0, decision_id="decision")
    assert ToolExecutionRecord.model_validate_json(call.model_dump_json()) == call


@pytest.mark.parametrize("changes", [
    {"index": 0}, {"step": 1, "decision_id": "d"}, {"step": 2, "index": 0, "decision_id": "d"},
    {"step": 0}, {"index": -1}, {"idempotency_key": ""}, {"tool_name": "a b"},
    {"created_at": NOW.replace(tzinfo=None)}, {"completed_at": NOW}, {"status": E.SUCCEEDED},
    {"status": E.SUCCEEDED, "completed_at": BEFORE}, {"error_code": "err"}, {"result": False},
    {"status": E.FAILED, "completed_at": NOW}, {"status": E.RETRYING}, {"unknown": 1},
])
def test_invalid_record(changes):
    with pytest.raises(ValidationError):
        record(**changes)


@pytest.mark.parametrize("changes", [
    {"run_attempt": 0}, {"attempt_no": -1}, {"status": A.TIMED_OUT, "finished_at": NOW},
    {"status": A.FAILED, "error_code": "err"}, {"error_message": "unexpected"},
    {"finished_at": NOW}, {"status": A.SUCCEEDED, "finished_at": BEFORE},
    {"status": A.UNKNOWN, "error_message": "x" * 513}, {"started_at": NOW.replace(tzinfo=None)},
])
def test_invalid_attempt(changes):
    fields = dict(execution_id=uuid4(), run_attempt=1, attempt_no=1, started_at=NOW)
    with pytest.raises(ValidationError):
        ToolExecutionAttempt(**(fields | changes))


def test_three_attempts_across_takeover_one_result():
    first = running(Policy.IDEMPOTENT)
    retry = finish(first, A.FAILED, error_code="RATE_LIMIT", retry=True)
    second = retry.start(run_attempt=1, at=NOW)
    with pytest.raises(ValueError):
        second.mark_lost(successor_run_attempt=1)
    lost = second.mark_lost(successor_run_attempt=2)
    from ai_read_harness.run.exceptions import RunOwnershipLost

    assert lost.latest.error_code == RunOwnershipLost.code
    assert lost.record.status is E.UNKNOWN and lost.latest.status is A.UNKNOWN
    assert lost.latest.finished_at is None
    with pytest.raises(ValueError):
        finish(lost, A.SUCCEEDED)
    cleared = lost.reconcile(attempt_id=second.latest.attempt_id, outcome=E.RETRYING, at=NOW)
    third = cleared.start(run_attempt=2, at=NOW)
    success = finish(third, A.SUCCEEDED, result={"hits": [1]})
    history = [retry, lost, success]
    assert len({c.record.execution_id for c in history}) == 1
    assert len({c.record.idempotency_key for c in history}) == 1
    assert len({c.latest.attempt_id for c in history}) == 3
    assert [(c.latest.run_attempt, c.latest.attempt_no) for c in history] == [(1, 1), (1, 2), (2, 3)]
    assert [c.latest.status for c in history] == [A.FAILED, A.UNKNOWN, A.SUCCEEDED]
    assert retry.latest.error_code == "RATE_LIMIT"
    assert success.record.error_code is None
    assert success.record.to_tool_result().output == {"hits": [1]}
    assert ToolExecution.model_validate_json(success.model_dump_json()) == success
    with pytest.raises(ValueError):
        success.start(run_attempt=2, at=NOW)


@pytest.mark.parametrize("value", [None, 0, False, "ok", [1], {"ok": True}])
def test_success_including_null(value):
    success = finish(running(), A.SUCCEEDED, result=value)
    assert success.record.status is E.SUCCEEDED
    assert success.record.to_tool_result().output == value


@pytest.mark.parametrize("policy,verified,allowed", [
    (Policy.SAFE, False, True), (Policy.IDEMPOTENT, False, True),
    (Policy.VERIFY_FIRST, False, False), (Policy.VERIFY_FIRST, True, True),
    (Policy.NEVER, True, False),
])
def test_timeout_retry_requires_reconciliation(policy, verified, allowed):
    call = running(policy)
    with pytest.raises(ValueError):
        finish(call, A.TIMED_OUT, error_code="TIMEOUT", retry=True)
    timeout = finish(call, A.TIMED_OUT, error_code="TIMEOUT")
    assert timeout.record.status is E.UNKNOWN
    with pytest.raises(ValueError):
        timeout.record.to_tool_result()
    with pytest.raises(ValueError):
        timeout.start(run_attempt=2, at=NOW)
    options = dict(attempt_id=timeout.latest.attempt_id, outcome=E.RETRYING,
                   at=NOW, verified_not_applied=verified)
    if allowed:
        assert timeout.reconcile(**options).record.status is E.RETRYING
    else:
        with pytest.raises(ValueError):
            timeout.reconcile(**options)


def test_verified_receipt_preserves_timeout_history():
    timeout = finish(running(), A.TIMED_OUT, error_code="TIMEOUT")
    with pytest.raises(ValueError):
        timeout.reconcile(attempt_id=uuid4(), outcome=E.SUCCEEDED, at=NOW)
    success = timeout.reconcile(attempt_id=timeout.latest.attempt_id, outcome=E.SUCCEEDED, at=NOW, result=42)
    assert success.latest == timeout.latest
    assert success.record.to_tool_result().output == 42


def test_final_failure_and_fencing():
    call = running()
    for invalid in ({"run_attempt": 2}, {"attempt_id": uuid4()}, {"at": BEFORE}):
        with pytest.raises(ValueError):
            finish(call, A.SUCCEEDED, **invalid)
    with pytest.raises(ValueError):
        finish(call, A.FAILED, error_code="DENIED", retry=True)
    failure = finish(call, A.FAILED, error_code="DENIED", error_message="Access denied")
    assert failure.record.to_tool_result().error_code == "DENIED"
    with pytest.raises(ValueError):
        finish(failure, A.SUCCEEDED)


def test_cancel_and_inconsistent_pair():
    pending = ToolExecution(record=record())
    cancelled = pending.cancel_waiting(at=NOW)
    assert cancelled.latest is None and cancelled.record.status is E.CANCELLED
    call = running()
    assert finish(call, A.CANCELLED).record.status is E.CANCELLED
    with pytest.raises(ValueError):
        call.cancel_waiting(at=NOW)
    with pytest.raises(ValueError):
        ToolExecution(record=pending.record, latest=call.latest)
    with pytest.raises(ValueError):
        ToolExecution(record=call.record)
    with pytest.raises(ValueError):
        ToolExecution(record=call.record, latest=running().latest)


def test_no_concurrent_retry_or_stale_claim():
    active = ToolExecution(record=record(retry_policy=Policy.SAFE)).start(run_attempt=2, at=NOW)
    with pytest.raises(ValueError):
        active.start(run_attempt=2, at=NOW)
    waiting = finish(active, A.FAILED, error_code="BUSY", retry=True)
    with pytest.raises(ValueError):
        waiting.start(run_attempt=1, at=NOW)
    with pytest.raises(ValueError):
        waiting.start(run_attempt=2, at=BEFORE)
