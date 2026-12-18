import pytest
from ai_read_harness.agent.state import dump_state, initial_state, restore_state
from ai_read_harness.checkpoints import (
    CheckpointConflict,
    CheckpointKey,
    CheckpointRef,
    CheckpointScope,
    InvalidCheckpoint,
    RecoveryIncompatible,
    WorkflowIdentity,
    next_checkpoint_ref,
)
from ai_read_harness.tools.identity import tool_execution_id
from pydantic import ValidationError

KEY = CheckpointKey(run_id="r1", scope=CheckpointScope.AGENT)


def test_independent_versions_and_cas():
    first = next_checkpoint_ref(KEY, current=None, expected_revision=None)
    assert first.revision == 1
    second = next_checkpoint_ref(KEY, current=first, expected_revision=1)
    assert second.revision == 2
    assert first.revision == 1
    for expected in [None, 1, 3]:
        with pytest.raises(CheckpointConflict):
            next_checkpoint_ref(KEY, current=second, expected_revision=expected)
    with pytest.raises(CheckpointConflict):
        next_checkpoint_ref(KEY, current=None, expected_revision=1)
    workflow = CheckpointKey(run_id="r1", scope=CheckpointScope.WORKFLOW)
    assert (
        next_checkpoint_ref(workflow, current=None, expected_revision=None).revision
        == 1
    )


@pytest.mark.parametrize(
    "key",
    [
        CheckpointKey(run_id="r2", scope=CheckpointScope.AGENT),
        CheckpointKey(run_id="r1", scope=CheckpointScope.WORKFLOW),
    ],
)
def test_owner_check_even_without_tool_calls(key):
    ref = CheckpointRef(key=KEY, revision=1)
    with pytest.raises(InvalidCheckpoint):
        ref.require_key(key)
    with pytest.raises(InvalidCheckpoint):
        next_checkpoint_ref(key, current=ref, expected_revision=1)


@pytest.mark.parametrize("revision", [True, 0, -1, "1", 1.0])
def test_no_invalid_revision(revision):
    with pytest.raises(ValidationError):
        CheckpointRef(key=KEY, revision=revision)
    with pytest.raises(ValueError):
        next_checkpoint_ref(KEY, current=None, expected_revision=revision)


@pytest.mark.parametrize("run_id", ["run A", "  run", "", 1, False])
def test_invalid_run_id_on_restore_and_tool_id(run_id):
    with pytest.raises(InvalidCheckpoint):
        restore_state(dump_state(initial_state({})), run_id=run_id, identity={})
    with pytest.raises(ValueError):
        tool_execution_id(run_id, 1, 0)


def test_workflow_identity():
    saved = WorkflowIdentity(name="workflow", version="1")
    saved.require_compatible(WorkflowIdentity(name="workflow", version="1"))
    for name, version in [("workflow", "2"), ("other", "1")]:
        with pytest.raises(RecoveryIncompatible):
            saved.require_compatible(WorkflowIdentity(name=name, version=version))
