from types import SimpleNamespace

from ai_read_harness.agent.config import AgentLimits, PolicyIdentity
from ai_read_harness.agent.progress import (
    DegradeReason,
    degradation_reason,
    stalled_turns,
)


class Keys:
    identity = PolicyIdentity(name="test.keys", version="1", configuration={})

    def evidence_keys(self, *, tool, arguments, payload):
        output = payload.get("output")
        if not isinstance(output, dict) or "error" in output:
            return frozenset()
        return frozenset(str(x) for x in output.get("keys", ()))


def turn(*items):
    calls = []
    results = []
    for name, arguments, payload in items:
        calls.append(SimpleNamespace(name=name, arguments=arguments))
        results.append(SimpleNamespace(payload=payload))
    return SimpleNamespace(
        assistant=SimpleNamespace(tool_calls=tuple(calls)), results=tuple(results)
    )


def state(*turns, steps=None):
    return {
        "steps": len(turns) if steps is None else steps,
        "committed_turns": list(turns),
    }


def test_duplicate_and_empty_turns_are_stalled():
    policy = Keys()
    value = state(
        turn(("read", {"a": 1}, {"output": {"keys": ["k1"]}})),
        turn(("read", {"a": 1}, {"output": {"keys": ["k1"]}})),
        turn(("read", {"a": 2}, {"output": {"keys": ["k1"]}})),
    )
    assert stalled_turns(value, policy) == 2
    blank = state(
        turn(("search", {"a": 1}, {"output": {"keys": []}})),
        turn(("search", {"a": 2}, {"error_code": "TOOL_EXECUTION_ERROR"})),
    )
    assert stalled_turns(blank, policy) == 2


def test_new_evidence_resets_stalled_turns():
    policy = Keys()
    value = state(
        turn(("read", {"a": 1}, {"output": {"keys": ["k1"]}})),
        turn(("read", {"a": 2}, {"output": {"keys": ["k1"]}})),
        turn(("read", {"a": 3}, {"output": {"keys": ["k2"]}})),
    )
    assert stalled_turns(value, policy) == 0


def test_parallel_turn_progresses_if_any_call_is_new():
    policy = Keys()
    value = state(
        turn(("read", {"a": 1}, {"output": {"keys": ["k1"]}})),
        turn(
            ("read", {"a": 1}, {"output": {"keys": ["k1"]}}),
            ("read", {"a": 2}, {"output": {"keys": ["k2"]}}),
        ),
    )
    assert stalled_turns(value, policy) == 0


def test_degradation_reason_prefers_no_progress():
    policy = Keys()
    limits = AgentLimits(max_steps=4, max_stalled_turns=2)
    value = state(
        turn(("read", {"a": 1}, {"output": {"keys": ["k1"]}})),
        turn(("read", {"a": 2}, {"output": {"keys": ["k1"]}})),
        turn(("read", {"a": 3}, {"output": {"keys": ["k1"]}})),
    )
    assert degradation_reason(value, limits, policy) is DegradeReason.NO_PROGRESS
    assert (
        degradation_reason(state(steps=3), limits, policy) is DegradeReason.STEP_GUARD
    )
    assert degradation_reason(state(steps=2), limits, None) is None
