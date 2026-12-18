"""Run a plain Workflow without loading the Agent layer."""

import asyncio

from ai_read_harness.checkpoints import WorkflowIdentity
from ai_read_harness.run.result import RunCompleted
from ai_read_harness.run.service import RunService
from ai_read_harness.workflows import WorkflowContext


class WordCount:
    identity = WorkflowIdentity(name="word-count", version="1")

    async def run(self, input: str, *, context: WorkflowContext) -> int:
        await context.ensure_active()
        return len(input.split())


async def main() -> None:
    service = RunService.in_memory()
    result = await service.run(workflow=WordCount(), input="Hello from Harness")
    if not isinstance(result, RunCompleted):
        raise RuntimeError(result.status)
    print(f"words={result.output}")


if __name__ == "__main__":
    asyncio.run(main())
