"""Offline example with one model decision, one pure tool and a final answer."""

import asyncio
import json

from ai_read_harness.agent import AgentConfig, AgentLimits, ToolExecutionRequest
from ai_read_harness.assembly import memory_runtime
from ai_read_harness.checkpoints import WorkflowIdentity
from ai_read_harness.models import (
    FinishReason,
    InputTokenCount,
    ModelAdapter,
    ModelBehavior,
    ModelCapabilities,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ModelSettings,
    ModelToolCall,
)
from ai_read_harness.run.result import RunCompleted
from ai_read_harness.run.service import RunService
from ai_read_harness.runtime.execution import AgentExecutionFactory
from ai_read_harness.tools import ToolBinding, ToolEffect, ToolExecutor, ToolRegistry
from ai_read_harness.workflows import WorkflowContext


CONFIG = AgentConfig(
    name="word-count",
    instructions="Count the words in the input using the supplied tool.",
    model_settings=ModelSettings(model="offline", max_output_tokens=64),
    limits=AgentLimits(max_steps=2),
    allowed_tools=("text__count",),
    model_timeout_seconds=5,
    default_tool_timeout_seconds=2,
)


class OfflineModel:
    """A deterministic ModelAdapter for this fixed two-call example."""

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
                arguments={"text": last.content},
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
        self,
        factory: AgentExecutionFactory,
        model: ModelAdapter,
        registry: ToolRegistry,
    ):
        self.factory = factory
        self.model = model
        self.registry = registry

    async def run(self, input: str, *, context: WorkflowContext) -> str:
        execution = await self.factory.create(context=context, config=CONFIG)
        view = self.registry.view(execution.context, allowed_names=CONFIG.allowed_tools)
        executor = ToolExecutor(
            view, default_timeout_seconds=CONFIG.default_tool_timeout_seconds
        )
        messages = (
            ModelMessage(role="system", content=CONFIG.instructions),
            ModelMessage(role="user", content=input),
        )

        async def respond(history):
            request = ModelRequest(
                **CONFIG.model_settings.model_dump(),
                messages=history,
                tools=view.model_tools(),
            )
            return await execution.invoke_model(
                self.model, request, timeout_seconds=CONFIG.model_timeout_seconds
            )

        decision = await respond(messages)
        if decision.finish_reason is not FinishReason.TOOL_CALLS:
            raise ValueError("Expected a tool decision")
        (call,) = decision.message.tool_calls
        result = await execution.execute_tool(
            executor,
            ToolExecutionRequest(
                decision_id="count",
                step=1,
                index=0,
                name=call.name,
                arguments=call.arguments,
            ),
        )
        if result.error_code:
            raise RuntimeError(result.error_code)
        reply = ModelMessage(
            role="tool",
            tool_call_id=call.provider_call_id,
            content=json.dumps({"output": result.output}),
        )
        final = await respond((*messages, decision.message, reply))
        if final.finish_reason is not FinishReason.STOP or not final.message.content:
            raise ValueError("Expected a final answer")
        return final.message.content


async def main() -> None:
    runtime = memory_runtime()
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
    workflow = CountWithTool(factory, OfflineModel(), registry)
    result = await service.run(workflow=workflow, input="Hello from Harness")
    if not isinstance(result, RunCompleted):
        raise RuntimeError(result.status)
    print(result.output)


if __name__ == "__main__":
    asyncio.run(main())
