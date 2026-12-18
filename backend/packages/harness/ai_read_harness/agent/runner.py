from typing import Protocol

from .config import AgentConfig
from .dependencies import AgentDependencies
from .execution import AgentExecution
from .input import AgentInput
from .result import AgentResult


class AgentRunner(Protocol):
    async def run(
        self,
        *,
        input: AgentInput,
        config: AgentConfig,
        dependencies: AgentDependencies,
        execution: AgentExecution,
    ) -> AgentResult: ...
