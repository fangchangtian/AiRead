"""Public outcomes, emitted only after the authority confirms a terminal status."""

from typing import Annotated, Generic, Literal, TypeVar

from pydantic import ConfigDict, Field
from typing_extensions import TypeAliasType

from ai_read_harness.contracts import Contract, Identifier, NonblankText

from .lifecycle import RunStatus

OutputT = TypeVar("OutputT")


class RunFailure(Contract):
    """Only approved public messages belong here, never raw exception text."""

    code: Identifier
    message: NonblankText

    @classmethod
    def workflow_failed(cls) -> "RunFailure":
        return cls(code="WORKFLOW_EXECUTION_FAILED", message="工作流执行失败")


class RunCompleted(Contract, Generic[OutputT]):
    # Direct workflows may return process-local objects with no JSON representation.
    model_config = ConfigDict(arbitrary_types_allowed=True)

    run_id: Identifier
    status: Literal[RunStatus.COMPLETED] = RunStatus.COMPLETED
    output: OutputT


class RunFailed(Contract):
    run_id: Identifier
    status: Literal[RunStatus.FAILED] = RunStatus.FAILED
    failure: RunFailure


class RunCancelled(Contract):
    run_id: Identifier
    status: Literal[RunStatus.CANCELLED] = RunStatus.CANCELLED


class RunTimedOut(Contract):
    run_id: Identifier
    status: Literal[RunStatus.TIMED_OUT] = RunStatus.TIMED_OUT


RunResult = TypeAliasType(
    "RunResult",
    Annotated[
        RunCompleted[OutputT] | RunFailed | RunCancelled | RunTimedOut,
        Field(discriminator="status"),
    ],
    type_params=(OutputT,),
)
