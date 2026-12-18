from abc import abstractmethod
from typing import Protocol, TypeVar

from ai_read_harness.checkpoints import WorkflowIdentity

from .context import WorkflowContext
from .inputs import WorkflowInputCodec

InputT = TypeVar("InputT", contravariant=True)
OutputT = TypeVar("OutputT", covariant=True)


class Workflow(Protocol[InputT, OutputT]):
    @property
    def identity(self) -> WorkflowIdentity: ...

    async def run(self, input: InputT, *, context: WorkflowContext) -> OutputT: ...


RecoverableInputT = TypeVar("RecoverableInputT")


class RecoverableWorkflow(
    Workflow[RecoverableInputT, OutputT], Protocol[RecoverableInputT, OutputT]
):
    @property
    def input_codec(self) -> WorkflowInputCodec[RecoverableInputT]: ...


class ResumableWorkflow(
    RecoverableWorkflow[RecoverableInputT, OutputT], Protocol[RecoverableInputT, OutputT]
):
    """Explicit continuation from validated Workflow facts and original input."""

    @abstractmethod
    async def resume(
        self, input: RecoverableInputT, *, context: WorkflowContext
    ) -> OutputT: ...
