"""Offline example with one model decision, one pure tool and a final answer."""

import argparse
import asyncio
import json

from ai_read_harness.agent import (
    AgentConfig,
    AgentDependencies,
    AgentInput,
    AgentLimits,
    AgentResult,
    AgentRunner,
    AgentStopped,
)
from ai_read_harness.agent.strategies.react import REACT
from ai_read_harness.assembly import memory_runtime
from ai_read_harness.checkpoints import WorkflowIdentity
from ai_read_harness.context import ContextPipeline
from ai_read_harness.models import (
    FinishReason,
    InputTokenCount,
    ModelBehavior,
    ModelCapabilities,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ModelSettings,
    ModelToolCall,
)
from ai_read_harness.observability import LoggingObserver
from ai_read_harness.run.result import RunCompleted
from ai_read_harness.run.service import RunService
from ai_read_harness.runtime.execution import AgentExecutionFactory
from ai_read_harness.tools import ToolBinding, ToolEffect, ToolRegistry
from ai_read_harness.workflows import WorkflowContext


def configuration(max_steps: int) -> AgentConfig:
    return AgentConfig(
        name="word-count",
        instructions="Count the words in the input using the supplied tool.",
        model_settings=ModelSettings(model="offline", max_output_tokens=64),
        limits=AgentLimits(max_steps=max_steps),
        allowed_tools=("text__count",),
        model_timeout_seconds=5,
        default_tool_timeout_seconds=2,
    )


class OfflineModel:
    """A deterministic ModelAdapter for this offline word-count example."""

    behavior = ModelBehavior(
        provider="offline", behavior_version="1", counting_version="1", generation={}
    )

    def capabilities(self, model: str) -> ModelCapabilities:
        return ModelCapabilities(
            context_window=4096, supports_tools=True, supports_streaming=False
        )

    def count_input_tokens(self, request: ModelRequest) -> InputTokenCount:
        return InputTokenCount(
            tokens=len(request.model_dump_json()), precision="estimated"
        )

    async def invoke(self, request, *, timeout_seconds, on_text=None) -> ModelResponse:
        last = request.messages[-1]
        if last.role == "user":
            call = ModelToolCall(
                provider_call_id="first",
                name=request.tools[0].name,
                arguments={"text": json.loads(last.content)["task"]},
            )
            return ModelResponse(
                finish_reason=FinishReason.TOOL_CALLS,
                message=ModelMessage(role="assistant", tool_calls=(call,)),
            )
        count = json.loads(last.content)["output"]
        return ModelResponse(
            finish_reason=FinishReason.STOP,
            message=ModelMessage(role="assistant", content=f"words={count}"),
        )


async def count_words(call, context):
    return len(call.arguments["text"].split())


class CountWithTool:
    identity = WorkflowIdentity(name="count-with-tool", version="1")

    def __init__(
        self, runner: AgentRunner, config: AgentConfig, dependencies: AgentDependencies
    ):
        self.runner = runner
        self.config = config
        self.dependencies = dependencies

    async def run(self, input: str, *, context: WorkflowContext) -> AgentResult:
        return await self.runner.run(
            context=context,
            input=AgentInput(task=input),
            config=self.config,
            dependencies=self.dependencies,
            resource_scope={},
        )


async def main(text: str, max_steps: int, observe: bool = False) -> None:
    runtime = memory_runtime(observers=(LoggingObserver(),) if observe else ())
    service = RunService(runtime=runtime)
    factory = AgentExecutionFactory(runtime=runtime)
    registry = ToolRegistry()
    registry.register(
        ToolBinding(
            source="text",
            name="count",
            description="Count whitespace-separated words.",
            handler=count_words,
            effect=ToolEffect.PURE,
            output_schema={"type": "integer"},
            input_schema={
                "type": "object",
                "required": ["text"],
                "properties": {"text": {"type": "string"}},
            },
        )
    )
    workflow = CountWithTool(
        runner=AgentRunner(graph=REACT, host=factory),
        config=configuration(max_steps),
        dependencies=AgentDependencies(
            model=OfflineModel(), registry=registry, context_builder=ContextPipeline()
        ),
    )
    result = await service.run(workflow=workflow, input=text)
    if not isinstance(result, RunCompleted):
        raise RuntimeError(result.status)
    outcome = result.output
    if isinstance(outcome, AgentStopped):
        print(f"stopped={outcome.reason.value} steps={outcome.usage.steps}")
    else:
        print(outcome.answer)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--text", default="Hello from Harness")
    parser.add_argument("--max-steps", type=int, default=2)
    parser.add_argument("--observe", action="store_true", help="Show execution events")
    args = parser.parse_args()
    asyncio.run(main(args.text, args.max_steps, args.observe))
