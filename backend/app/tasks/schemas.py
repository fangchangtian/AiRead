"""Public HTTP shapes. No runtime or storage imports at API import time."""

from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, JsonValue


class TaskStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    CANCELLING = "cancelling"
    FINALIZING = "finalizing"
    SUCCEEDED = "succeeded"
    STOPPED = "stopped"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"


class CreateTask(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    task_type: str = Field(pattern=r"^\S+$")
    input: dict[str, JsonValue]


class TaskReceipt(BaseModel):
    task_id: str


class StopUsage(BaseModel):
    steps: int
    reported_tokens: int
    unknown_usage_steps: int
    total_tokens: int | None


class StopDetails(BaseModel):
    reason: str
    usage: StopUsage


class TaskSnapshot(TaskReceipt):
    queue_blocked: bool = False
    can_recheck: bool = False
    task_type: str
    created_at: datetime
    status: TaskStatus
    result: dict[str, JsonValue] | None
    stopped: StopDetails | None
    error_code: str | None
