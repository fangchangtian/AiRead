"""Latest-only, Attempt-scoped LangGraph saver. No dynamic object loading."""

import asyncio
from typing import Literal, Protocol
from uuid import UUID, uuid4

from langgraph.checkpoint.base import BaseCheckpointSaver, CheckpointTuple
from langgraph.types import Send
from pydantic import JsonValue, PositiveInt

from ai_read_harness.checkpoints import (
    CheckpointPayload,
    CheckpointRef,
    CheckpointSnapshot,
    InvalidCheckpoint,
    RecoveryIncompatible,
    RecoveryResourceMissing,
)
from ai_read_harness.contracts import Contract, canonical_json
from ai_read_harness.models import ModelToolCall
from ai_read_harness.observability.observer import emit
from ai_read_harness.tools import ToolView

from .config import AgentLimits
from .graph import GraphDefinition
from .identity import RecoveryIdentity
from .state import (
    AgentState,
    CommittedToolTurn,
    ModelDecision,
    TurnToolResult,
    initial_state,
    merge_tool_results,
    restore_state,
)
from .stopping import AgentStopReason


class CheckpointWriter(Protocol):
    async def commit(
        self,
        *,
        commit_id: UUID,
        expected_revision: int | None,
        payload: CheckpointPayload,
    ) -> CheckpointRef: ...


class ModelOutcomeUnknown(RecoveryResourceMissing):
    code = "MODEL_OUTCOME_UNKNOWN"


# Only these immutable contracts can occur in Agent channels and Send arguments.
_TYPES = {
    c.__name__: c
    for c in (ModelToolCall, CommittedToolTurn, ModelDecision, TurnToolResult)
}


def _pack(value):
    if isinstance(value, Send):
        return ["send", value.node, _pack(value.arg)]
    if isinstance(value, AgentStopReason):
        return ["stop", value.value]
    if type(value) in _TYPES.values():
        return [type(value).__name__, value.model_dump(mode="json")]
    if isinstance(value, dict) and all(isinstance(k, str) for k in value):
        return ["map", {k: _pack(v) for k, v in value.items()}]
    if isinstance(value, list):
        return ["list", [_pack(x) for x in value]]
    if type(value) in (str, int, float, bool, type(None)):
        return value
    raise InvalidCheckpoint("Unsupported graph channel value")


def _unpack(value):
    if not isinstance(value, list):
        if isinstance(value, dict):
            raise InvalidCheckpoint("Untagged map")
        return value
    if len(value) == 3 and value[0] == "send" and isinstance(value[1], str):
        return Send(value[1], _unpack(value[2]))
    tag, data = value
    if tag == "map":
        return {k: _unpack(v) for k, v in data.items()}
    if tag == "list" and isinstance(data, list):
        return [_unpack(x) for x in data]
    if tag == "stop":
        return AgentStopReason(data)
    return _TYPES[tag].model_validate_json(canonical_json(data))


class _Position(Contract):
    v: Literal[4]
    id: str
    ts: str
    channel_values: JsonValue
    channel_versions: dict[str, PositiveInt]
    versions_seen: dict[str, dict[str, PositiveInt]]
    updated_channels: list[str] | None
    step: int
    source: Literal["input", "loop"]
    pending: dict[str, list[tuple[str, JsonValue]]]
    model_inflight: bool


class AgentCheckpointer(BaseCheckpointSaver[int]):
    def __init__(
        self,
        *,
        writer: CheckpointWriter,
        head: CheckpointSnapshot | None,
        run_id: str,
        identity: RecoveryIdentity,
        view: ToolView,
        graph: GraphDefinition,
        limits: AgentLimits,
        allow_regeneration: bool,
    ):
        super().__init__()
        self.writer = writer
        self.revision = head.ref.revision if head else None
        self.run_id = run_id
        self.identity = identity
        self.tools = view.model_tools()
        self.graph = graph
        self.limits = limits
        self.allow_regeneration = allow_regeneration
        self.lock = asyncio.Lock()
        self.position: _Position | None = None
        self.terminal: AgentState | None = None
        if head:
            if (head.payload.format, head.payload.version) != ("langgraph", "1"):
                raise RecoveryIncompatible("Unsupported graph checkpoint format")
            try:
                position = _Position.model_validate_json(head.payload.data)
                self.terminal = self._validate(position)
            except (TypeError, KeyError, AttributeError, ValueError, IndexError) as exc:
                raise InvalidCheckpoint("Malformed graph checkpoint") from exc
            self.position = position
            if (
                position.model_inflight
                and not position.pending
                and not allow_regeneration
            ):
                raise ModelOutcomeUnknown("Prior model request may have been sent")

    def with_allowlist(self, extra_allowlist):
        # LangGraph normally shallow-copies savers to configure its own serializer.
        # This saver uses only the closed JSON codec above and owns one CAS cursor.
        return self

    def _validate(self, p: _Position) -> AgentState | None:
        UUID(p.id)
        values = _unpack(p.channel_values)
        if (
            not isinstance(values, dict)
            or not values.keys() <= p.channel_versions.keys()
        ):
            raise InvalidCheckpoint("Invalid graph channels")
        if p.source == "input":
            if (
                p.step != -1
                or canonical_json(p.channel_values)
                != canonical_json(_pack({"__start__": initial_state(self.identity)}))
                or p.pending
                or p.model_inflight
            ):
                raise InvalidCheckpoint("Invalid graph input")
            return None
        raw = {k: values[k] for k in AgentState.__annotations__}
        state = restore_state(
            raw, run_id=self.run_id, identity=self.identity, expected_tools=self.tools
        )
        if (
            p.step < 0
            or state["steps"] > self.limits.max_steps
            or _pack(state) != _pack(raw)
        ):
            raise InvalidCheckpoint("Invalid graph state or step")
        sends = values.pop("__pregel_tasks", [])
        routes = set(values) - state.keys()
        if (
            not isinstance(sends, list)
            or any(not isinstance(x, Send) for x in sends)
            or any(
                not k.startswith("branch:to:")
                or values[k] is not None
                or p.channel_versions[k]
                <= p.versions_seen.get(k.removeprefix("branch:to:"), {}).get(k, 0)
                for k in routes
            )
        ):
            raise InvalidCheckpoint("Invalid graph routing channels")
        terminal = state["answer"] is not None or state["stop_reason"] is not None
        if terminal == bool(routes or sends) or (
            terminal and (p.pending or p.model_inflight)
        ):
            raise InvalidCheckpoint("Graph position disagrees with terminal status")
        if self.graph.validate_position:
            self.graph.validate_position(state, routes, sends, self.limits)
        if p.model_inflight and (sends or not routes or len(p.pending) > 1):
            raise InvalidCheckpoint("Model call outside its graph position")
        if p.pending and not (p.model_inflight or sends):
            raise InvalidCheckpoint("Orphan task writes")
        for task, writes in p.pending.items():
            UUID(task)
            if not writes:
                raise InvalidCheckpoint("Empty task writes")
            if p.model_inflight:
                self._check_model_writes(state, writes)
            else:
                for _, v in writes:
                    _unpack(v)
        return state if terminal else None

    def _check_model_writes(self, state, writes):
        # A completed response can survive even if the subsequent full save failed.
        update = {}
        sends = []
        for key, encoded in writes:
            if key == "__pregel_tasks":
                sends.append(_unpack(encoded))
            elif key in update or key not in {
                "steps",
                "reported_tokens",
                "unknown_usage_steps",
                "answer",
                "stop_reason",
                "decision",
            }:
                raise InvalidCheckpoint("Invalid pending model channel")
            else:
                update[key] = _unpack(encoded)
        counts = {"steps", "reported_tokens", "unknown_usage_steps"}
        outcomes = {"answer", "stop_reason", "decision"}
        if not counts <= update.keys() or len(outcomes & update.keys()) != 1:
            raise InvalidCheckpoint("Incomplete pending response")
        merged = state | update
        after = restore_state(
            merged,
            run_id=self.run_id,
            identity=self.identity,
            expected_tools=self.tools,
        )
        if (
            _pack(after) != _pack(merged)
            or after["steps"] != state["steps"] + 1
            or after["steps"] > self.limits.max_steps
            or after["reported_tokens"] < state["reported_tokens"]
            or after["unknown_usage_steps"] - state["unknown_usage_steps"] not in (0, 1)
            or bool(sends) != (after["decision"] is not None)
        ):
            raise InvalidCheckpoint("Invalid pending model outcome")
        if self.graph.validate_position:
            self.graph.validate_position(after, set(), sends, self.limits)

    async def _save(self, p: _Position) -> None:
        terminal = self._validate(p)
        ref = await self.writer.commit(
            commit_id=uuid4(),
            expected_revision=self.revision,
            payload=CheckpointPayload(
                format="langgraph", version="1", data=p.model_dump_json().encode()
            ),
        )
        self.revision = ref.revision
        self.position = p
        self.terminal = terminal

    async def begin_model(self) -> None:
        async with self.lock:
            p = self.position
            if not p or p.pending or self.terminal:
                raise InvalidCheckpoint("Missing clean model position")
            if p.model_inflight and not self.allow_regeneration:
                raise ModelOutcomeUnknown("Cannot repeat a model request")
            self.allow_regeneration = False
            await self._save(p.model_copy(update={"model_inflight": True}))

    def _address(self, config):
        cfg = config["configurable"]
        if cfg["thread_id"] != self.run_id or cfg.get("checkpoint_ns"):
            raise InvalidCheckpoint("Unexpected graph thread or namespace")
        return cfg.get("checkpoint_id")

    async def aget_tuple(self, config):
        requested = self._address(config)
        p = self.position
        if requested and (not p or p.id != requested):
            raise RecoveryIncompatible("Historical graph replay is disabled")
        if not p:
            return None
        checkpoint = p.model_dump(
            exclude={"pending", "model_inflight", "source", "step"}
        )
        checkpoint["channel_values"] = _unpack(p.channel_values)
        return CheckpointTuple(
            config={
                "configurable": {
                    "thread_id": self.run_id,
                    "checkpoint_ns": "",
                    "checkpoint_id": p.id,
                }
            },
            checkpoint=checkpoint,
            metadata={"source": p.source, "step": p.step, "parents": {}},
            pending_writes=[
                (task, k, _unpack(v))
                for task, writes in p.pending.items()
                for k, v in writes
            ],
        )

    async def aput(self, config, checkpoint, metadata, new_versions):
        async with self.lock:
            parent = self._address(config)
            if parent != (self.position.id if self.position else None):
                raise InvalidCheckpoint("Graph predecessor changed")
            data = dict(checkpoint)
            data["channel_values"] = _pack(data["channel_values"])
            p = _Position(
                **data,
                step=metadata["step"],
                source=metadata["source"],
                pending={},
                model_inflight=False,
            )
            await self._save(p)
            # A node update alone does not establish a recoverable turn.
            turns = checkpoint["channel_values"].get("committed_turns")
            if (
                "committed_turns" in new_versions
                and turns
                and isinstance(turns[-1], CommittedToolTurn)
            ):
                turn = turns[-1]
                emit("turn_committed", step=turn.step, decision_id=turn.decision_id)
            return {
                "configurable": {
                    "thread_id": self.run_id,
                    "checkpoint_ns": "",
                    "checkpoint_id": p.id,
                }
            }

    async def aput_writes(self, config, writes, task_id, task_path=""):
        # START and CommitTurn are deterministic pure steps. Never serialize exceptions.
        if not writes or any(
            k.startswith("__") and k != "__pregel_tasks" for k, _ in writes
        ):
            return
        async with self.lock:
            p = self.position
            if not p or self._address(config) != p.id:
                return  # A newer complete superstep already incorporates these writes.
            # During an authorized regeneration the fresh context can reject
            # the request before dispatch. No response exists to cache then.
            if p.model_inflight and len(writes) == 1 and writes[0][0] == "stop_reason":
                return
            if not p.model_inflight and not _unpack(p.channel_values).get(
                "__pregel_tasks"
            ):
                return
            batch = [(k, _pack(v)) for k, v in writes]
            if task_id in p.pending:
                if p.pending[task_id] != batch:
                    raise InvalidCheckpoint("Conflicting writes for one task")
                return
            await self._save(
                p.model_copy(update={"pending": {**p.pending, task_id: batch}})
            )

    async def check_tasks(self, graph, options) -> AgentState | None:
        # Inspect the actual scheduled tasks before applying any cached outputs.
        # Supplying the current id here suppresses the live projection only.
        current = {**options["configurable"], "checkpoint_id": self.position.id}
        snapshot = await graph.aget_state({"configurable": current})
        if not snapshot.tasks or not self.position.pending.keys() <= {
            t.id for t in snapshot.tasks
        }:
            raise InvalidCheckpoint("Missing or mismatched graph tasks")

        p = self.position
        if p.source == "input":
            return None
        values = _unpack(p.channel_values)
        state = {k: values[k] for k in AgentState.__annotations__}
        if not p.pending or p.model_inflight:
            return state
        results = state["current_results"]
        for task in snapshot.tasks:
            if task.id not in p.pending:
                continue
            if self.graph.validate_branch:
                packet = values["__pregel_tasks"][task.path[1]]
                writes = [(k, _unpack(v)) for k, v in p.pending[task.id]]
                self.graph.validate_branch(state, self.run_id, packet, writes)
                for key, value in writes:
                    if key == "current_results":
                        results = merge_tool_results(results, value)
        # A detached projection for evidence checks only. LangGraph applies
        # the original pending writes itself during resume.
        return {**state, "current_results": results}
