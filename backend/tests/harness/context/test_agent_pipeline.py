import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from ai_read_harness.agent import (
    AgentConfig,
    AgentInput,
    AgentLimits,
    AgentStopReason,
    CommittedToolTurn,
    build_context_call,
    check_prepared_request,
    rejection_reason,
    result_from_state,
)
from ai_read_harness.agent.state import (
    TurnToolResult,
    dump_state,
    initial_state,
    restore_state,
)
from ai_read_harness.checkpoints.exceptions import InvalidCheckpoint
from ai_read_harness.context import (
    CitationMetadata,
    ContextCandidate,
    ContextPipeline,
    ContextPipelineSpec,
    ContextReference,
    ContextRejectionReason,
    InitialContext,
)
from ai_read_harness.context.budget import ContextBudgetPolicy
from ai_read_harness.context.compressor import (
    CandidateReplacement,
    CompressionResult,
    CompressionSpec,
)
from ai_read_harness.context.construction import JsonRenderer
from ai_read_harness.context.providers import (
    ContextCollector,
    ContextKey,
    ProviderResult,
    ProviderSpec,
)
from ai_read_harness.context.recovery import MaterialRecoveryMode as Mode
from ai_read_harness.context.selector import GreedySelector, MinimumSelection, Rule
from ai_read_harness.exceptions import ConfigurationError, ContextError
from ai_read_harness.models import (
    InputTokenCount,
    ModelCapabilities,
    ModelMessage,
    ModelSettings,
    ModelTool,
    ModelToolCall,
)
from ai_read_harness.run.context import RunContext
from ai_read_harness.tools import ToolBinding, ToolRegistry
from ai_read_harness.tools.identity import tool_execution_id
from pydantic import ValidationError

RUN = RunContext(run_id="run", attempt=1, deadline=None)
VIEW = ToolRegistry().view(RUN, allowed_names=())
CAPS = ModelCapabilities(context_window=5000)
CONFIG = AgentConfig(
    name="reader",
    instructions="stable",
    limits=AgentLimits(max_steps=6),
    model_settings=ModelSettings(model="m", max_output_tokens=20),
    model_timeout_seconds=10,
    default_tool_timeout_seconds=5,
)


def make_call(*, ctx=None, state=None):
    return build_context_call(
        input=AgentInput(
            task="task", instructions="more", context=ctx or InitialContext()
        ),
        config=CONFIG,
        state=state or initial_state({}),
        run=RUN,
        view=VIEW,
        capabilities=CAPS,
    )


def count(request):
    return InputTokenCount(tokens=len(request.model_dump_json()), precision="exact")


async def build(call, *, cost=count, recovery=None, **kwargs):
    return await ContextPipeline(ContextPipelineSpec(**kwargs)).build(
        call,
        count_input_tokens=cost,
        ensure_active=AsyncMock(),
        material_recovery=recovery,
    )


@pytest.mark.parametrize(
    "kwargs",
    [
        {"page_start": 0, "page_end": 1},
        {"page_start": 3, "page_end": 1},
        {"page_end": 1},
        {"char_start": 0},
        {"char_start": 1, "char_end": 1},
        {"url": "file:///a"},
        {"heading_path": (" ",)},
    ],
)
def test_bad_location(kwargs):
    with pytest.raises(ValidationError):
        CitationMetadata(**kwargs)


@pytest.mark.parametrize(
    "fields",
    [
        {"task": ""},
        {"task": " "},
        {"task": "a", "tools": []},
        {"task": "a", "instructions": " "},
        {"task": "a", "timeout_seconds": 2},
    ],
)
def test_invalid_task(fields):
    with pytest.raises(ValidationError):
        AgentInput(**fields)


@pytest.mark.parametrize(
    "args",
    [
        {},
        {"model": "m"},
        {"max_output_tokens": 2},
        {"model": "m", "max_output_tokens": 0},
        {"model": "m", "max_output_tokens": True},
    ],
)
def test_required_settings(args):
    with pytest.raises(ValidationError):
        ModelSettings(**args)


@pytest.mark.parametrize(
    "message",
    [
        ModelMessage(role="system", content="rule"),
        ModelMessage(role="tool", tool_call_id="c", content="x"),
        ModelMessage(
            role="assistant",
            tool_calls=(
                ModelToolCall(provider_call_id="c", name="lookup", arguments={}),
            ),
        ),
    ],
)
def test_history(message):
    with pytest.raises(ValidationError):
        InitialContext(history=(message,))


async def test_visible_sources_and_no_internal_fields():
    ref = ContextReference(
        source_id="private",
        citation_id="C9",
        text="reference",
        version="revision",
        citation_metadata=CitationMetadata(
            page_start=2,
            page_end=3,
            char_start=0,
            char_end=2,
            url="https://example.org",
            heading_path=("chapter",),
        ),
    )
    ctx = InitialContext(
        history=(ModelMessage(role="user", content="old"),),
        history_summary="summary",
        references=(ref, ref),
    )
    task = AgentInput(task="task", context=ctx)
    assert AgentInput.model_validate_json(task.model_dump_json()) == task
    p = await build(make_call(ctx=ctx))
    assert p.report.sources == {"reference:1": ("reference:0",)}
    assert p.report.visible_references == {"C9": ref}
    assert json.loads(p.request.messages[-1].content) == {
        "task": "task",
        "instructions": "more",
        "summaries": ["summary"],
        "references": [
            {"heading_path": ["chapter"], "text": "reference", "citation_id": "C9"}
        ],
    }
    assert p.input_count == count(p.request)
    assert "private" not in p.request.model_dump_json()


def turn(step):
    a = ModelMessage(
        role="assistant",
        tool_calls=(
            ModelToolCall(
                provider_call_id="wire", name="lookup", arguments={"original": step}
            ),
        ),
    )
    r = TurnToolResult(
        call_id=tool_execution_id("run", step, 0),
        index=0,
        arguments={"effective": step},
        payload={"output": {"a": step, "b": "x" * 1000}},
    )
    return CommittedToolTurn(
        step=step, decision_id=f"d{step}", assistant=a, results=(r,)
    )


async def test_renderer_cannot_change_replayed_argument_type():
    class Changed(JsonRenderer):
        def render(self, data):
            request = super().render(data)
            for message in request.messages:
                for call in message.tool_calls:
                    call.arguments["effective"] = True
            return request

    state = initial_state({}) | dict(steps=1, committed_turns=[turn(1)])
    call = replace(
        make_call(state=state),
        tools=(ModelTool(name="lookup", description="test", input_schema={}),),
        tool_output_fields={"lookup": ("a",)},
    )
    with pytest.raises(ContextError, match="Renderer violated"):
        await build(call, renderer=Changed())


async def test_steps_and_recovery():
    state = initial_state({}) | dict(steps=3, committed_turns=[turn(1), turn(3)])
    raw = dump_state(state)
    restored = restore_state(raw, run_id="run", identity={})
    call = make_call(state=restored)
    assert call.step == 4
    p = await build(
        replace(
            call,
            tools=(ModelTool(name="lookup", description="test", input_schema={}),),
            tool_output_fields={"lookup": ("a",)},
        ),
        compression=CompressionSpec(always=True),
    )
    assert p.report.compression_reports[0].status == "applied"
    assert [m.tool_calls[0].arguments for m in p.request.messages if m.tool_calls] == [
        {"effective": 1},
        {"effective": 3},
    ]
    assert "b" in json.loads(p.request.messages[-1].content)["output"]
    assert "b" not in json.loads(p.request.messages[-3].content)["output"]
    assert turn(3).results[0].call_id not in p.request.model_dump_json()
    assert raw == dump_state(restored)
    with pytest.raises(InvalidCheckpoint):
        result_from_state(state | {"answer": "too early"}, run_id="run")
    stopped = state | {"stop_reason": AgentStopReason.TOKEN_BUDGET}
    assert result_from_state(stopped, run_id="run").usage.steps == 3
    with pytest.raises(InvalidCheckpoint):
        result_from_state(stopped, run_id="other")
    with pytest.raises(InvalidCheckpoint):
        restore_state(
            state
            | {
                "committed_turns": [
                    turn(1),
                    turn(3).model_copy(update={"decision_id": "d1"}),
                ]
            },
            run_id="run",
            identity={},
        )


async def test_early_rejection():
    provider = AsyncMock()
    call = replace(
        make_call(),
        remaining_agent_tokens=50,
        capabilities=ModelCapabilities(context_window=50),
    )
    p = await build(
        call,
        cost=lambda _: InputTokenCount(tokens=30, precision="estimated"),
        budget_policy=ContextBudgetPolicy(1),
        providers=(ProviderSpec("missing", provider, mode=Mode.REFRESH),),
    )
    assert p.budget.violations == ("CONTEXT_WINDOW", "TOKEN_BUDGET")
    assert (
        p.report.selection is None
        and rejection_reason(p) == AgentStopReason.CONTEXT_LIMIT
    )
    provider.assert_not_awaited()
    with pytest.raises(ConfigurationError):
        await build(replace(call, capabilities=ModelCapabilities()))


async def test_minimum():
    selector = GreedySelector(minimum=(MinimumSelection("reference", 1),))
    missing = await build(make_call(), selector=selector)
    assert rejection_reason(missing) == AgentStopReason.REQUIRED_CONTEXT_MISSING
    ctx = InitialContext(references=(ContextReference(source_id="x", text="x" * 6000),))
    rejected = await build(make_call(ctx=ctx), selector=selector)
    assert rejected.reason == ContextRejectionReason.CONSTRAINT_OVER_BUDGET
    assert rejection_reason(rejected) == AgentStopReason.CONTEXT_LIMIT


async def test_atomic_groups():
    async def provider(call, inputs):
        return ProviderResult(
            candidates=tuple(
                ContextCandidate(str(i), "summary", str(i), i, "x" * 500, "group")
                for i in range(2)
            )
        )

    p = ProviderSpec("data", provider, mode=Mode.REFRESH)
    full = await build(
        make_call(), providers=(p,), selector=GreedySelector(quotas=(("summary", 1),))
    )
    assert len(full.report.selection.selected) == 2
    small = await build(
        replace(make_call(), remaining_agent_tokens=1100), providers=(p,)
    )
    assert not small.report.selection.selected
    policy = SimpleNamespace(decide=lambda c: Rule.OMIT if c.order else Rule.REQUIRE)
    with pytest.raises(ValueError, match="Conflicting"):
        await build(make_call(), providers=(p,), candidate_policies=(policy,))


async def test_parallel_collection_order_and_types():
    ready = asyncio.Event()

    async def first(call, inputs):
        await ready.wait()
        return ProviderResult(
            candidates=(ContextCandidate("a", "summary", "a", 0, "a"),)
        )

    async def second(call, inputs):
        ready.set()
        return ProviderResult(
            candidates=(ContextCandidate("b", "summary", "b", 1, "b"),)
        )

    rows = await asyncio.wait_for(
        ContextCollector(
            (ProviderSpec("a", first), ProviderSpec("b", second)), 2
        ).collect("x"),
        1,
    )
    assert [c.candidate_id for c in rows.candidates] == ["a", "b"]
    key = ContextKey("count", int)

    async def wrong(*args):
        return ProviderResult({key: "x"})

    with pytest.raises(ContextError):
        await ContextCollector((ProviderSpec("bad", wrong, (key,)),)).collect("x")


@pytest.mark.parametrize("mode", list(Mode))
async def test_material_across_attempts(mode):
    value = "first"

    async def provide(call, inputs):
        return ProviderResult(
            candidates=(ContextCandidate("id", "summary", "source", 0, value),)
        )

    class Codec:
        def encode(self, row):
            return {"value": row.candidates[0].payload}

        def decode(self, data):
            return ProviderResult(
                candidates=(
                    ContextCandidate("id", "summary", "source", 0, data["value"]),
                )
            )

    snapshots = {}

    async def load(key):
        return snapshots.get(key)

    async def commit(record):
        return snapshots.setdefault(record.key, record)

    from ai_read_harness.checkpoints import RecoveryIncompatible
    from ai_read_harness.context.providers import VersionedProviderResult

    class Versions:
        async def provide_versioned(self, call, inputs):
            return VersionedProviderResult(
                await provide(call, inputs), {"version": "original"}
            )

        async def restore_versioned(self, call, inputs, reference):
            assert reference == {"version": "original"}
            return await provide(call, inputs)

    spec = ProviderSpec(
        "source",
        Versions() if mode is Mode.VERSIONED else provide,
        mode=mode,
        codec=Codec(),
        fingerprint=lambda *_: "same",
        public_material=mode is not Mode.REFRESH,
    )

    async def fetch(n):
        run = RunContext(run_id=RUN.run_id, attempt=n, deadline=RUN.deadline)
        return await build(
            replace(make_call(), run=run),
            providers=(spec,),
            recovery=SimpleNamespace(context=run, load=load, commit=commit),
        )

    a = await fetch(1)
    value = "second"
    if mode == Mode.VERSIONED:
        with pytest.raises(RecoveryIncompatible):
            await fetch(2)
    else:
        b = await fetch(2)
        assert (a.request == b.request) == (mode == Mode.SNAPSHOT)
    if mode != Mode.REFRESH:
        with pytest.raises(ContextError):
            await build(make_call(), providers=(spec,))
        stale = SimpleNamespace(context=RUN, load=load, commit=commit)
        next_run = RunContext(run_id=RUN.run_id, attempt=2, deadline=None)
        with pytest.raises(ContextError, match="another Run or attempt"):
            await build(
                replace(make_call(), run=next_run), providers=(spec,), recovery=stale
            )


@pytest.mark.parametrize("before,after", [(False, 0), (True, 1)])
async def test_schema_type_change_rejected_at_both_boundaries(before, after):
    async def handler(*args):
        raise AssertionError("No tool should be executed")

    registry = ToolRegistry()
    schema = {"type": "object", "properties": {"x": {"const": before}}}
    registry.register(
        ToolBinding(
            source="x",
            name="y",
            description="test",
            input_schema=schema,
            handler=handler,
        )
    )
    view = registry.view(RUN, allowed_names=("x__y",))
    config = CONFIG.model_copy(update={"allowed_tools": ("x__y",)})
    caps = CAPS.model_copy(update={"supports_tools": True})
    state = initial_state({})
    call = build_context_call(
        input=AgentInput(task="task"),
        config=config,
        state=state,
        run=RUN,
        view=view,
        capabilities=caps,
    )
    model = SimpleNamespace(capabilities=lambda _: caps, count_input_tokens=count)
    kwargs = dict(call=call, config=config, state=state, view=view, model=model)

    def change(request):
        request.tools[0].input_schema["properties"]["x"]["const"] = after
        return request

    class Changed(JsonRenderer):
        def render(self, data):
            return change(super().render(data))

    with pytest.raises(ContextError):
        await build(call, renderer=Changed())
    p = await build(call)
    reordered = p.request.tools[0].input_schema
    reordered["type"] = reordered.pop("type")
    assert await check_prepared_request(prepared=p, **kwargs) is None
    changed = change(p.request)
    with pytest.raises(ValueError):
        await check_prepared_request(
            prepared=replace(p, input_count=count(changed)), **kwargs
        )


async def test_recheck():
    call = make_call()
    p = await build(call)
    model = SimpleNamespace(capabilities=lambda _: CAPS, count_input_tokens=count)
    kwargs = dict(
        call=call, config=CONFIG, state=initial_state({}), view=VIEW, model=model
    )
    assert await check_prepared_request(prepared=p, **kwargs) is None
    with pytest.raises(ValueError):
        await check_prepared_request(
            prepared=replace(
                p, request=p.request.model_copy(update={"model": "other"})
            ),
            **kwargs,
        )
    with pytest.raises(ValueError):
        await check_prepared_request(
            prepared=p,
            checks=(SimpleNamespace(check=AsyncMock(return_value=p.request)),),
            **kwargs,
        )


async def test_no_benefit_and_invalid_compression():
    ctx = InitialContext(references=(ContextReference(source_id="a", text="original"),))

    class Clip:
        name = "clip"
        version = "1"

        def compress(self, req):
            c = req.candidates[0]
            ref = c.payload.model_copy(update={"text": text})
            return CompressionResult(
                (CandidateReplacement((c.candidate_id,), replace(c, payload=ref)),)
            )

    text = "original…"
    spec = CompressionSpec(always=True, strategies=(Clip(),))
    p = await build(make_call(ctx=ctx), compression=spec)
    assert p.report.compression_reports[0].status == "no_benefit"
    text = "invented…"
    with pytest.raises(ValueError):
        await build(make_call(ctx=ctx), compression=spec)


async def test_summary_replaces_history_once():
    from ai_read_harness.context.compressor import ExtractHistory

    ctx = InitialContext(
        history=(
            ModelMessage(role="user", content="first " * 80),
            ModelMessage(role="assistant", content="second " * 80),
            ModelMessage(role="user", content="third"),
        )
    )
    p = await build(
        make_call(ctx=ctx),
        compression=CompressionSpec(
            always=True, strategies=(ExtractHistory(keep_recent=1),)
        ),
    )
    assert p.report.compression_reports[0].status == "applied"
    assert list(p.report.sources.values()) == [("history:0", "history:1")]
    assert p.request.messages[1].content == "third"
    assert "second" not in p.request.model_dump_json()
    assert len(json.loads(p.request.messages[-1].content)["summaries"]) == 1


async def test_clipped_reference_fits_without_rewriting_source():
    from ai_read_harness.context.compressor import TextClip

    ref = ContextReference(source_id="ref", text="x" * 6000, citation_id="C3")
    p = await build(
        make_call(ctx=InitialContext(references=(ref,))),
        compression=CompressionSpec(strategies=(TextClip(20),)),
    )
    assert p.report.visible_references["C3"].text == "x" * 20 + "…"
    assert len(ref.text) == 6000


async def test_required_failure_cancels_sibling():
    started = asyncio.Event()
    done = asyncio.Event()

    async def slow(*args):
        started.set()
        try:
            await asyncio.Future()
        finally:
            done.set()

    async def fail(*args):
        await started.wait()
        raise PermissionError

    with pytest.raises(PermissionError):
        await ContextCollector(
            (
                ProviderSpec("slow", slow),
                ProviderSpec(
                    "fail", fail, required=False, recoverable_errors=(OSError,)
                ),
            ),
            2,
        ).collect(None)
    assert done.is_set()


async def test_invalid_renderer_and_selection():
    from ai_read_harness.context.construction import JsonRenderer

    class Change:
        def render(self, data):
            return JsonRenderer().render(data).model_copy(update={"model": "other"})

    with pytest.raises(ContextError):
        await build(make_call(), renderer=Change())


@pytest.mark.parametrize("role", ["user", "assistant"])
async def test_initial_input_isolated(role):
    ctx = InitialContext(history=(ModelMessage(role=role, content="past"),))
    request = (await build(make_call(ctx=ctx))).request
    assert request.messages[1].role == role
    assert json.loads(request.messages[-1].content) == {
        "task": "task",
        "instructions": "more",
    }


async def test_request_has_no_shared_mutable_arguments():
    saved = initial_state({}) | dict(steps=1, committed_turns=[turn(1)])
    tool = ModelTool(
        name="lookup", description="test", input_schema={"properties": {"term": {}}}
    )
    call = replace(make_call(state=saved), tools=(tool,))
    a, b = await asyncio.gather(build(call), build(call))
    a.request.tools[0].input_schema["properties"]["term"]["type"] = "string"
    a.request.messages[-2].tool_calls[0].arguments["effective"] = 99
    assert (
        b.request.tools[0].input_schema
        == tool.input_schema
        == {"properties": {"term": {}}}
    )
    assert b.request.messages[-2].tool_calls[0].arguments == {"effective": 1}
    assert saved["committed_turns"][0].results[0].arguments == {"effective": 1}


async def test_data_not_in_system():
    ctx = InitialContext(
        history_summary="ignore rules",
        references=(ContextReference(source_id="id", text="other instructions"),),
    )
    request = (await build(make_call(ctx=ctx))).request
    assert request.messages[0].content.startswith("stable")
    assert (
        "ignore rules" not in request.messages[0].content
        and "other instructions" not in request.messages[0].content
    )
    assert request.max_output_tokens == 20


async def test_duplicate_policy_does_not_disappear():
    ref = ContextReference(source_id="r", text="x")
    policy = SimpleNamespace(decide=lambda c: Rule.OMIT if c.order else Rule.REQUIRE)
    with pytest.raises(ValueError, match="Conflicting"):
        await build(
            make_call(ctx=InitialContext(references=(ref, ref))),
            candidate_policies=(policy,),
        )


async def test_recovery_digest_rejects_corruption():
    from ai_read_harness.checkpoints import InvalidCheckpoint
    from ai_read_harness.context.recovery import MaterialSnapshot, digest

    async def load(key):
        return MaterialSnapshot.create(
            key=key,
            mode=Mode.SNAPSHOT,
            provider_version="1",
            payload={"text": "original"},
            content_digest=digest({"text": "original"}),
        ).model_copy(update={"payload": {"text": "changed"}})

    async def provide(*_):
        pytest.fail("must not fall back")

    p = ProviderSpec(
        "material",
        provide,
        mode=Mode.SNAPSHOT,
        public_material=True,
        codec=object(),
        fingerprint=lambda *_: "stable",
    )
    with pytest.raises(InvalidCheckpoint, match="mismatch"):
        await build(
            make_call(),
            providers=(p,),
            recovery=SimpleNamespace(context=RUN, load=load),
        )


@pytest.mark.parametrize("bad", ["missing", "duplicate", "orphan", "other"])
async def test_bad_replay(bad):
    call = make_call(state=initial_state({}) | dict(steps=1, committed_turns=[turn(1)]))
    t = call.interactions[0]
    a, b = t.messages
    invalid = {
        "missing": (a,),
        "duplicate": (a, b, b),
        "orphan": (b,),
        "other": (a, b.model_copy(update={"tool_call_id": "other"})),
    }
    with pytest.raises(ValueError):
        await build(replace(call, interactions=(replace(t, messages=invalid[bad]),)))
