import asyncio

import pytest
from ai_read_harness.context.providers import (
    ContextCollector,
    ContextKey,
    ProviderResult,
    ProviderSpec,
)
from ai_read_harness.exceptions import ContextError, ExecutionTimeoutError
from ai_read_harness.run.exceptions import RunOwnershipLost


async def collect_context(call, strategy, **kwargs):
    collector = ContextCollector(strategy(call))
    return await collector.collect(call, exports=tuple(collector.keys), **kwargs)


async def test_providers_read_their_dependencies_from_a_fresh_store():
    source: ContextKey[str] = ContextKey("source", str)
    result: ContextKey[str] = ContextKey("result", str)
    seen = []

    async def provide_source(call, store):
        seen.append((call, "source"))
        return ProviderResult({source: call})

    async def provide_result(call, store):
        seen.append((call, "result"))
        return ProviderResult({result: store.read(source).upper()})

    def strategy(call):
        return (
            ProviderSpec("source", provide_source, (source,)),
            ProviderSpec("result", provide_result, (result,), inputs=(source,)),
        )

    first = await collect_context("first", strategy)
    second = await collect_context("second", strategy)
    assert first.read(result) == "FIRST"
    assert second.read(result) == "SECOND"
    assert seen == [
        ("first", "source"),
        ("first", "result"),
        ("second", "source"),
        ("second", "result"),
    ]


@pytest.mark.parametrize(
    "problem", ["order", "missing", "duplicate", "cycle", "optional"]
)
async def test_invalid_plan_is_rejected_before_any_provider_runs(problem):
    first: ContextKey[str] = ContextKey("first", str)
    second: ContextKey[str] = ContextKey("second", str)

    async def unexpected(call, store):
        pytest.fail("Invalid plan performed provider I/O")

    a = ProviderSpec("first", unexpected, (first,))
    b = ProviderSpec("second", unexpected, (second,), inputs=(first,))
    plans = {
        "order": (b, a),
        "missing": (b,),
        "duplicate": (
            a,
            ProviderSpec("second", unexpected, (ContextKey("first", str),)),
        ),
        "cycle": (ProviderSpec("first", unexpected, (first,), inputs=(second,)), b),
        "optional": (ProviderSpec("first", unexpected, (first,), required=False), b),
    }
    with pytest.raises(ContextError):
        await collect_context(None, lambda _: plans[problem])


async def test_optional_sources_report_skip_timeout_empty_and_discard_partial_outputs():
    ready, timed, dependent, absent, skip = (
        ContextKey(name, object)
        for name in ("ready", "timed", "dependent", "absent", "skip")
    )

    async def begin(call, store):
        return ProviderResult({ready: {"session": [call]}})

    async def slow(call, store):
        await asyncio.Future()

    async def no_data(call, store):
        return ProviderResult({absent: None}, reason="summary_missing_or_stale")

    async def unexpected(call, store):
        pytest.fail("Skipped provider performed I/O")

    def strategy(call):
        return (
            ProviderSpec("begin", begin, (ready,)),
            ProviderSpec(
                "timeout", slow, (timed,), required=False, timeout_seconds=0.01
            ),
            ProviderSpec(
                "dependent", unexpected, (dependent,), inputs=(timed,), required=False
            ),
            ProviderSpec("no_data", no_data, (absent,), required=False),
            ProviderSpec(
                "skip",
                unexpected,
                (skip,),
                required=False,
                skip_if=lambda *_: "no_visible_evidence",
            ),
        )

    first, second = await asyncio.gather(
        collect_context("a", strategy), collect_context("b", strategy)
    )
    assert [(r.status, r.reason) for r in first.reports] == [
        ("available", None),
        ("timed_out", "provider_timeout"),
        ("skipped", "dependency_unavailable"),
        ("empty", "summary_missing_or_stale"),
        ("skipped", "no_visible_evidence"),
    ]
    assert not first.has(timed) and not first.candidates
    first.read(ready)["session"].append("mutated")
    assert first.read(ready) == {"session": ["a"]} and second.read(ready) == {
        "session": ["b"]
    }


@pytest.mark.parametrize("interruption", ["cancel", "lease", "deadline"])
async def test_interruption_stops_collection_before_a_later_provider(interruption):
    first, second = ContextKey("first", str), ContextKey("second", str)
    started = asyncio.Event()
    release = asyncio.Event()
    valid = True

    async def slow(call, store):
        started.set()
        await release.wait()
        return ProviderResult({first: "late"})

    async def unexpected(call, store):
        pytest.fail("Collection proceeded after interruption")

    async def ensure_active():
        if not valid:
            raise RunOwnershipLost()

    plan = (
        ProviderSpec("slow", slow, (first,), required=False),
        ProviderSpec("next", unexpected, (second,)),
    )
    deadline = (
        asyncio.get_running_loop().time() + 0.04 if interruption == "deadline" else None
    )
    task = asyncio.create_task(
        collect_context(
            None, lambda _: plan, deadline=deadline, ensure_active=ensure_active
        )
    )
    await asyncio.wait_for(started.wait(), 1)
    if interruption == "cancel":
        task.cancel()
        error = asyncio.CancelledError
    elif interruption == "lease":
        valid = False
        release.set()
        error = RunOwnershipLost
    else:
        error = ExecutionTimeoutError
    with pytest.raises(error):
        await asyncio.wait_for(task, 1)
