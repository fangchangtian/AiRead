"""Derive the last observed activity from a bounded event window."""

from collections.abc import Iterable
from dataclasses import dataclass

from ai_read_harness.events.progress import AgentPhase, ProgressEvent
from ai_read_harness.run.lifecycle import RunStatus
from ai_read_harness.run.models import RunRecord


@dataclass(frozen=True, slots=True)
class ProgressSnapshot:
    run_id: str
    attempt: int
    status: RunStatus
    phase: AgentPhase | None
    step: int | None
    tools: tuple[ProgressEvent, ...]


def project_progress(
    run: RunRecord, events: Iterable[ProgressEvent], *, owner_active: bool = True
) -> ProgressSnapshot:
    """Use a fresh authoritative Run and suppress activity on known loss of ownership."""
    empty = ProgressSnapshot(run.run_id, run.last_attempt, run.status, None, None, ())
    if run.status is not RunStatus.RUNNING or not owner_active:
        return empty
    current = {
        event.sequence: event
        for event in events
        if event.run_id == run.run_id and event.attempt == run.last_attempt
    }
    phase = step = None
    tools: dict[str, ProgressEvent] = {}
    for sequence in sorted(current):
        event = current[sequence]
        if event.event_type in ("attempt_finished", "run_finalized"):
            return empty
        if event.event_type in (
            "agent_completed",
            "agent_stopped",
            "agent_failed",
            "agent_interrupted",
        ):
            return empty
        if event.phase is None:
            continue
        if event.step != step or event.phase is not AgentPhase.EXECUTING_TOOLS:
            tools.clear()
        phase, step = event.phase, event.step
        if event.call_id:
            tools[event.call_id] = event
    return ProgressSnapshot(
        run.run_id, run.last_attempt, run.status, phase, step, tuple(tools.values())
    )
