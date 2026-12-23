import asyncio

import pytest

from ai_read_harness.tools import ToolResult, ToolOutcomeUnknown
from ai_read_harness.exceptions import ExecutionTimeoutError, ToolExecutionError
from ai_read_harness.run.context import RunContext
from ai_read_harness.run.exceptions import RunCancellationRequested, RunOwnershipLost
from ai_read_harness.tools import (
    InvalidToolDefinition, ToolBinding, ToolCallRejected, ToolEffect, ToolExecutor, ToolRegistry, ToolTimedOut,
)


def binding(handler, **options):
    return ToolBinding(**({
        "source": "local", "name": "lookup", "description": "Look up a term",
        "input_schema": {
            "type": "object", "properties": {"term": {"type": "string"}}, "required": ["term"],
        },
        "handler": handler, "effect": ToolEffect.PURE,
    } | options))


def make_executor(*bindings, deadline=None, allowed_names=None):
    registry = ToolRegistry()
    registry.register(*bindings)
    context = RunContext(run_id="run", attempt=1, deadline=deadline)
    names = [item.public_name for item in bindings] if allowed_names is None else allowed_names
    return ToolExecutor(registry.view(context, allowed_names=names), default_timeout_seconds=1)


def prepare(executor, *, call_id="internal-1", name="local__lookup", arguments=None):
    return executor.prepare(call_id=call_id, name=name, arguments={"term": "alpha"} if arguments is None else arguments)


async def test_executor_runs_local_and_remote_using_detached_intents():
    seen = []

    async def local(call, context):
        seen.append((call.call_id, context.run_id, context.deadline, call.arguments["term"], call.retry_safe))
        call.arguments["term"] = "changed by handler"
        return {"found": ["alpha"]}

    async def remote(call, context):
        seen.append((call.call_id, context.run_id, context.deadline, call.arguments["term"], call.retry_safe))
        return "ALPHA"

    executor = make_executor(binding(local, retry_safe=True), binding(remote, source="remote", output_schema=True))
    args = {"term": "alpha"}
    local_call = prepare(executor, arguments=args)
    args["term"] = "changed by caller"
    local_call.call.arguments["term"] = "changed in copy"
    local_result = await executor.execute(local_call)
    remote_result = await executor.execute(prepare(executor, call_id="internal-2", name="remote__lookup"))
    assert (local_result.output, remote_result.output) == ({"found": ["alpha"]}, "ALPHA")
    assert local_result.call.arguments == {"term": "alpha"}
    assert [(call_id, run_id, term, retry) for call_id, run_id, _, term, retry in seen] == [
        ("internal-1", "run", "alpha", True), ("internal-2", "run", "alpha", False),
    ]
    assert all(deadline is None for _, _, deadline, _, _ in seen)


@pytest.mark.parametrize(("call_id", "name", "arguments", "code"), [
    (" ", "local__lookup", {"term": "alpha"}, "INVALID_TOOL_CALL"),
    ("internal-1", "unknown__lookup", {"term": "alpha"}, "TOOL_NOT_AVAILABLE"),
    ("internal-1", "remote__lookup", {"term": "alpha"}, "TOOL_NOT_AVAILABLE"),
    ("internal-1", "local__lookup", {}, "TOOL_SCHEMA_VIOLATION"),
    ("internal-1", "local__lookup", {"term": 7}, "TOOL_SCHEMA_VIOLATION"),
    ("internal-1", "local__lookup", {"term": "alpha", "extra": float("nan")}, "TOOL_SCHEMA_VIOLATION"),
    ("internal-1", "local__lookup", [], "INVALID_TOOL_CALL"),
])
async def test_invalid_calls_are_rejected_before_dispatch(call_id, name, arguments, code):
    async def never(call, context):
        pytest.fail("Invalid tool call was dispatched")

    executor = make_executor(binding(never), binding(never, source="remote"), allowed_names=["local__lookup"])
    with pytest.raises(ToolCallRejected) as error:
        await executor.execute(prepare(executor, call_id=call_id, name=name, arguments=arguments))
    assert (error.value.call_id, error.value.code) == (call_id, code)


async def test_prepared_call_cannot_cross_tool_views():
    async def never(call, context):
        pytest.fail("Call was executed with a different tool view")

    prepared = prepare(make_executor(binding(never)))
    with pytest.raises(ToolCallRejected, match="different tool view"):
        await make_executor(binding(never)).execute(prepared)


@pytest.mark.parametrize(("output", "schema", "code"), [
    (None, None, None),
    (None, {"type": "object"}, "TOOL_INVALID_OUTPUT"),
    ({"number": [float("inf")]}, None, "TOOL_INVALID_OUTPUT"),
    ({"not_json": set()}, None, "TOOL_INVALID_OUTPUT"),
    (ToolExecutionError("Private backend detail"), None, "TOOL_EXECUTION_ERROR"),
])
async def test_result_errors_and_json_null_roundtrip_in_tool_contract(output, schema, code):
    async def handler(call, context):
        if isinstance(output, Exception):
            raise output
        return output

    executor = make_executor(binding(handler, output_schema=schema))
    result = await executor.execute(prepare(executor))
    assert (result.call.call_id, result.output, result.error_code) == ("internal-1", None, code)
    serialized = result.model_dump_json()
    assert ("error_code" in serialized) == (code is not None)
    assert "Private backend detail" not in serialized
    assert ToolResult.model_validate_json(serialized) == result


async def test_expired_run_deadline_prevents_dispatch_and_caps_tool_budget(monkeypatch):
    loop = asyncio.get_running_loop()
    now = loop.time()
    seen = []

    async def handler(call, context):
        seen.append(context.deadline)
        return "OK"

    executor = make_executor(binding(handler, timeout_seconds=30), deadline=now + 2)
    prepared = prepare(executor)
    await executor.execute(prepared)
    assert seen == [now + 2]
    monkeypatch.setattr(loop, "time", lambda: now + 3)
    with pytest.raises(ExecutionTimeoutError):
        prepare(executor)
    with pytest.raises(ExecutionTimeoutError):
        await executor.execute(prepared)
    assert seen == [now + 2]


@pytest.mark.parametrize("deadline_source", ["tool", "run", "handler"])
async def test_timeout_cancels_handler_and_distinguishes_deadline_source(deadline_source):
    exited = asyncio.Event()

    async def waiting(call, context):
        try:
            if deadline_source == "handler":
                raise TimeoutError("transport deadline")
            await asyncio.Future()
        finally:
            exited.set()

    run_deadline = asyncio.get_running_loop().time() + 0.1 if deadline_source == "run" else None
    executor = make_executor(binding(waiting, timeout_seconds=0.03 if deadline_source == "tool" else 1),
                             deadline=run_deadline)
    error_type = ExecutionTimeoutError if deadline_source == "run" else ToolTimedOut
    with pytest.raises(error_type) as error:
        await executor.execute(prepare(executor))
    if deadline_source != "run":
        assert (error.value.code, error.value.call_id) == ("TOOL_TIMEOUT", "internal-1")
    assert exited.is_set()


async def test_parent_task_cancellation_reaches_waiting_handler():
    started, exited = asyncio.Event(), asyncio.Event()

    async def waiting(call, context):
        try:
            started.set()
            await asyncio.Future()
        finally:
            exited.set()

    executor = make_executor(binding(waiting, timeout_seconds=10))
    task = asyncio.create_task(executor.execute(prepare(executor)))
    await asyncio.wait_for(started.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert exited.is_set()


async def test_interrupted_transport_reports_unknown_outcome_with_call_id():
    async def remote(call, context):
        raise ConnectionError("lost connection after submission")

    executor = make_executor(binding(remote))
    with pytest.raises(ToolOutcomeUnknown) as error:
        await executor.execute(prepare(executor))
    assert (error.value.code, error.value.call_id) == ("TOOL_OUTCOME_UNKNOWN", "internal-1")
    assert isinstance(error.value.__cause__, ConnectionError)


@pytest.mark.parametrize("value", [0, -1, True, float("nan"), float("inf"), 10**500])
def test_tool_timeout_registration_rejects_invalid_values(value):
    async def handler(call, context):
        return None

    with pytest.raises(InvalidToolDefinition, match="finite and positive"):
        make_executor(binding(handler, timeout_seconds=value))



@pytest.mark.parametrize("fault", [ExecutionTimeoutError, RunOwnershipLost, RunCancellationRequested])
async def test_control_failures_escape_tool_wrapper(fault):
    error = fault()

    async def handler(call, context):
        assert context is executor.context
        raise error

    executor = make_executor(binding(handler), deadline=asyncio.get_running_loop().time() + 60)
    with pytest.raises(fault) as raised:
        await executor.execute(prepare(executor))
    assert raised.value is error
