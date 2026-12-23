import json
from dataclasses import FrozenInstanceError, replace
from uuid import NAMESPACE_URL, uuid5

import pytest
from ai_read_harness.agent import AgentInput
from ai_read_harness.agent.config import (
    AgentConfig,
    AgentLimits,
    config_snapshot,
    restore_config,
)
from ai_read_harness.agent.context import authorized_tools, build_context_call
from ai_read_harness.agent.dependencies import AgentDependencies
from ai_read_harness.agent.identity import (
    PolicyIdentity,
    build_input_identity,
    identity_digests,
)
from ai_read_harness.agent.state import ModelDecision, dump_state, initial_state, restore_state
from ai_read_harness.checkpoints.exceptions import InvalidCheckpoint, RecoveryIncompatible
from ai_read_harness.context import ContextPipeline, ContextPipelineSpec
from ai_read_harness.models import (
    InputTokenCount,
    ModelBehavior,
    ModelCapabilities,
    ModelMessage,
    ModelSettings,
    ModelToolCall,
)
from ai_read_harness.run.context import RunContext
from ai_read_harness.tools import (
    InvalidToolDefinition,
    RetryPolicy,
    ToolBinding,
    ToolEffect,
    ToolExecutor,
    ToolNotAvailable,
    ToolRegistry,
)
from ai_read_harness.tools.identity import tool_execution_id
from pydantic import ValidationError

RUN = RunContext(run_id="run", attempt=1, deadline=None)
PROMPT = AgentInput(task="question")
DEFAULT_AGENT_CONTEXT = ContextPipelineSpec()
BUILDER = ContextPipeline()
CAPS = ModelCapabilities(context_window=500, supports_tools=True)


def config(**changes):
    return AgentConfig(
        **(
            dict(
                name="planner",
                instructions="role",
                model_settings=ModelSettings(model="m", max_output_tokens=12),
                limits=AgentLimits(max_steps=3),
                allowed_tools=("book__lookup",),
                model_timeout_seconds=15,
                default_tool_timeout_seconds=8,
            )
            | changes
        )
    )


async def lookup(call, context):
    raise AssertionError("Contract preparation must never invoke the tool")


def binding(**changes):
    return ToolBinding(
        source="book",
        name="lookup",
        description="Search",
        handler=lookup,
        input_schema={"type": "object"},
        **changes,
    )


def view(run=RUN, **changes):
    registry = ToolRegistry()
    registry.register(
        binding(**changes), replace(binding(), name="hidden", version="independent")
    )
    return registry.view(run, allowed_names=config().allowed_tools)


def identity(provider="local", generation=None, **changes):
    return build_input_identity(
        **(
            dict(
                config=config(),
                input=PROMPT,
                view=view(),
                context_builder=BUILDER,
                graph_name="test",
                graph_version="1",
                behavior=ModelBehavior(
                    provider=provider,
                    generation=generation or {},
                    behavior_version="1",
                    counting_version="1",
                ),
                capabilities=CAPS,
                resource_scope={"revision": "r1"},
            )
            | changes
        )
    )


@pytest.mark.parametrize(
    "values",
    [
        {"max_steps": 0},
        {"max_steps": True},
        {"max_steps": "3"},
        {"max_total_tokens": 0},
        {"max_parallel_tools": 0},
        {"max_parallel_tools": 4},
        {"max_parallel_tools": False},
        {"max_stalled_turns": 0},
        {"max_stalled_turns": True},
        {"max_stalled_turns": "2"},
    ],
)
def test_limits(values):
    with pytest.raises(ValidationError):
        AgentLimits(**({"max_steps": 3} | values))


@pytest.mark.parametrize(
    "values",
    [
        {"name": " "},
        {"model_timeout_seconds": 0},
        {"model_timeout_seconds": float("inf")},
        {"default_tool_timeout_seconds": float("nan")},
        {"allowed_tools": ("bad",)},
        {"allowed_tools": ("a__b__c",)},
        {"allowed_tools": ("a__" + "b" * 62,)},
        {"fallback_instructions": " "},
    ],
)
def test_config_rejects_invalid_values(values):
    with pytest.raises(ValidationError):
        config(**values)


def test_snapshot_is_complete_and_detached():
    original = config(allowed_tools=("z__b", "a__b", "z__b"))
    assert original.allowed_tools == ("a__b", "z__b")
    snapshot = config_snapshot(original)
    assert restore_config(snapshot) == restore_config(json.dumps(snapshot)) == original
    del snapshot["config"]["limits"]["max_total_tokens"]
    with pytest.raises(InvalidCheckpoint):
        restore_config(snapshot)
    assert original.limits.max_total_tokens is None
    with pytest.raises(ValidationError):
        original.name = "other"


@pytest.mark.parametrize("version", [1, 2, True, 1.0, "1", None])
def test_version(version):
    with pytest.raises(InvalidCheckpoint):
        restore_config(config_snapshot(config()) | {"snapshot_version": version})


@pytest.mark.parametrize("policy", list(RetryPolicy))
def test_policy_projection_and_id_stability(policy):
    tool = view(retry_policy=policy).resolve("book__lookup")
    assert tool.retry_policy is policy
    assert tool.retry_safe is (policy is RetryPolicy.SAFE)
    executor = ToolExecutor(view(retry_policy=policy), default_timeout_seconds=8)
    prepared = executor.prepare(call_id="id", name=tool.public_name, arguments={})
    assert prepared.retry_policy is policy
    assert prepared.call.retry_safe is (policy is RetryPolicy.SAFE)
    assert (
        identity(view=view(retry_policy=policy)).tools["book__lookup"]["retry_policy"]
        == policy.value
    )
    assert tool_execution_id("r", 1, 0) == str(uuid5(NAMESPACE_URL, "r:1:0"))


def test_legacy_policies_and_tool_versions():
    assert binding(retry_safe=True).retry_policy is RetryPolicy.SAFE
    assert binding(retry_safe=False).retry_policy is RetryPolicy.NEVER
    with pytest.raises(InvalidToolDefinition):
        binding(retry_policy=RetryPolicy.VERIFY_FIRST, retry_safe=True)
    with pytest.raises(InvalidToolDefinition):
        view(version=" ")


def test_restore_pending_with_successor_view():
    owner = view()
    first = identity(view=owner)
    successor = view(RunContext(run_id=RUN.run_id, attempt=2, deadline=123))
    call = ModelToolCall(provider_call_id="p", name="book__lookup", arguments={})
    decision = ModelDecision(
        decision_id="d1",
        available_tools=authorized_tools(config(), owner),
        message=ModelMessage(role="assistant", tool_calls=(call,)),
    )
    state = initial_state(first) | {"decision": decision, "steps": 1}
    restored = restore_state(
        dump_state(state), run_id=RUN.run_id, identity=identity(view=successor),
        stored_identity=first, expected_tools=authorized_tools(config(), successor),
    )
    assert restored == state


def test_effective_inputs_are_the_only_authority():
    first = identity()
    next_attempt = identity(view=view(RunContext(run_id=RUN.run_id, attempt=2, deadline=123)))
    assert first == next_attempt
    state = initial_state(first)
    assert restore_state(state, run_id=RUN.run_id, identity=next_attempt) == state
    assert set(first.tools) == {"book__lookup"}
    empty = ToolRegistry().view(RUN, allowed_names=())
    assert authorized_tools(config(allowed_tools=()), view=empty) == ()
    with pytest.raises(ValueError, match="allowlist"):
        identity(view=empty)
    with pytest.raises(ToolNotAvailable):
        ToolRegistry().view(RUN, allowed_names=config().allowed_tools)


@pytest.mark.parametrize(
    "section,changes",
    [
        ("config", {"config": config(model_timeout_seconds=10)}),
        ("graph", {"graph_version": "2"}),
        ("model", {"provider": "different"}),
        ("input", {"resource_scope": {"revision": "r2"}}),
        ("tools", {"view": view(version="2")}),
        ("tools", {"view": view(output_schema=True)}),
        ("tools", {"view": view(retry_policy=RetryPolicy.IDEMPOTENT)}),
        ("tools", {"view": view(effect=ToolEffect.READ_ONLY)}),
        ("context", {"context_builder": replace(BUILDER, pipeline_version="3")}),
        (
            "context",
            {
                "context_builder": replace(
                    BUILDER, spec=replace(DEFAULT_AGENT_CONTEXT, strategy_version="3")
                )
            },
        ),
    ],
)
def test_diagnose_and_reject_incompatible_identity(section, changes):
    first, second = identity(), identity(**changes)
    left, right = identity_digests(first), identity_digests(second)
    assert {key for key in left if left[key] != right[key]} == {section}
    with pytest.raises(RecoveryIncompatible):
        restore_state(initial_state(first), run_id=RUN.run_id, identity=second, stored_identity=first)
    with pytest.raises(InvalidCheckpoint):
        restore_state(initial_state(second), run_id=RUN.run_id, identity=second, stored_identity=first)


def test_policy_order_and_detached_model_settings():
    policies = [
        PolicyIdentity(name=name, version="1", configuration={}) for name in ("a", "b")
    ]
    assert identity(policies=policies) != identity(policies=policies[::-1])
    params = {"options": {"a": 1, "b": 2}}
    captured = identity(generation=params)
    params["options"]["a"] = 3
    assert identity_digests(captured) == identity_digests(
        identity(generation={"options": {"b": 2, "a": 1}})
    )
    with pytest.raises(ValueError):
        identity(generation={"temperature": float("nan")})


async def test_default_builder_uses_authorized_request():
    deps = AgentDependencies(
        model=object(), registry=ToolRegistry(), context_builder=BUILDER
    )
    with pytest.raises(FrozenInstanceError):
        deps.registry = ToolRegistry()
    deps.registry.register(binding())
    authorized = deps.registry.view(RUN, allowed_names=config().allowed_tools)
    call = build_context_call(
        input=PROMPT,
        config=config(),
        state=initial_state(identity()),
        run=RUN,
        view=authorized,
        capabilities=CAPS,
    )

    async def active():
        pass

    prepared = await deps.context_builder.build(
        call,
        count_input_tokens=lambda _: InputTokenCount(tokens=1, precision="exact"),
        ensure_active=active,
    )
    assert prepared.request.tools == authorized.model_tools()
    assert config().model_timeout_seconds == 15
    assert "timeout_seconds" not in prepared.request.model_dump()
    assert "tools" not in PROMPT.model_dump()


def test_credentials_and_display_are_outside_recovery():
    assert (
        identity(capabilities=CAPS.model_copy(update={"supports_streaming": True}))
        == identity()
    )
    assert (
        identity(capabilities=CAPS.model_copy(update={"context_window": 501}))
        != identity()
    )
    assert identity(input=AgentInput(task="changed")) != identity()
    assert identity(config=config(instructions="changed")) != identity()
    assert identity().identity_version == 2


def test_nested_config_missing_field():
    saved = config_snapshot(config())
    del saved["config"]["model_settings"]["max_output_tokens"]
    with pytest.raises(InvalidCheckpoint):
        restore_config(saved)
