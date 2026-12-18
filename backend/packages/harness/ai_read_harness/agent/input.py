from pydantic import Field

from ai_read_harness.context.inputs import InitialContext
from ai_read_harness.contracts import Contract, NonblankText


class AgentInput(Contract):
    task: NonblankText
    instructions: NonblankText | None = None
    context: InitialContext = Field(default_factory=InitialContext)
