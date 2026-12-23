import asyncio
import json
from collections import deque
from unittest.mock import AsyncMock

import httpx
import pytest
from ai_read_harness.models import (
    FinishReason,
    InputTokenCount,
    ModelAdapter,
    ModelCapabilities,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ModelTool,
    ModelToolCall,
    ModelUsage,
)
from ai_read_harness.models.exceptions import (
    InvalidModelOutput,
    InvalidModelRequest,
    InvalidToolArguments,
    LLMConnectionError,
    LLMRateLimitError,
    LLMTimeoutError,
    ModelAuthenticationError,
    ModelCapabilityError,
    ModelServiceError,
)
from pydantic import SecretStr, ValidationError

from app.infrastructure.deepseek import DeepSeekConfig, DeepSeekModelAdapter

MODEL = "deepseek-v4-flash"
MAX_OUTPUT_TOKENS = 128
TIMEOUT_SECONDS = 15
PROFILE = ModelCapabilities(
    context_window=1_000_000,
    supports_tools=True,
    supports_streaming=True,
    max_output_tokens=384_000,
)
TOOL = ModelTool(
    name="lookup_word",
    description="Look up the spelling of a synthetic test word.",
    input_schema={
        "type": "object",
        "properties": {"word": {"type": "string"}},
        "required": ["word"],
    },
)


def request_for(model=MODEL, *, tools=(), prompt="Reply READY.") -> ModelRequest:
    return ModelRequest(
        model=model,
        messages=(ModelMessage(role="user", content=prompt),),
        tools=tools,
        max_output_tokens=MAX_OUTPUT_TOKENS,
    )


def tool_message(call_id: str, value: str) -> ModelMessage:
    return ModelMessage(role="tool", tool_call_id=call_id, content=value)


def chat_response(reason, *, content=None, calls=None, usage=None):
    message = {"role": "assistant"}
    if content is not None:
        message["content"] = content
    if calls is not None:
        message["tool_calls"] = calls
    return httpx.Response(
        200,
        json={
            "choices": [{"finish_reason": reason, "message": message}],
            "usage": usage,
        },
    )


def wire_call(call_id="call_1", arguments='{"word":"alpha"}'):
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": TOOL.name, "arguments": arguments},
    }


def deepseek(client):
    return DeepSeekModelAdapter(
        client, DeepSeekConfig(api_key=SecretStr("test")), reserve=AsyncMock()
    )


async def test_budget_denial_never_reaches_transport():
    from ai_read_harness.exceptions import ModelError

    reserve = AsyncMock(side_effect=ModelError("Daily provider allowance exhausted"))
    transport = httpx.MockTransport(lambda _: pytest.fail("Unexpected dispatch"))
    async with httpx.AsyncClient(transport=transport) as client:
        adapter = DeepSeekModelAdapter(
            client, DeepSeekConfig(api_key=SecretStr("test")), reserve=reserve
        )
        with pytest.raises(ModelError, match="allowance exhausted"):
            await adapter.invoke(request_for(), timeout_seconds=TIMEOUT_SECONDS)
    reserve.assert_awaited_once_with()


async def test_timeout_is_per_call_and_not_part_of_model_payload():
    received = []

    def handle(request):
        assert "timeout_seconds" not in json.loads(request.content)
        received.append(request.extensions["timeout"]["read"])
        return chat_response("stop", content="ok")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        adapter = deepseek(client)
        request = request_for()
        for seconds in (2.5, 1):
            await adapter.invoke(request, timeout_seconds=seconds)
        for invalid in (0, -1, float("inf"), float("nan"), True):
            with pytest.raises(InvalidModelRequest):
                await adapter.invoke(request, timeout_seconds=invalid)
    assert received == [2.5, 1]


async def test_deepseek_stream_keeps_private_fields_out_and_joins_tool_arguments():
    def frame(delta, finish=None):
        value = {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
        return "data: " + json.dumps(value, ensure_ascii=False) + "\n\n"

    body = (
        frame({"reasoning_content": "private"})
        + frame({"content": "查词"})
        + frame(
            {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "call-1",
                        "type": "function",
                        "function": {"name": TOOL.name, "arguments": '{"word":"'},
                    }
                ]
            }
        )
        + frame(
            {"tool_calls": [{"index": 0, "function": {"arguments": '书"}'}}]},
            "tool_calls",
        )
        + 'data: {"choices":[],"usage":{"total_tokens":19}}\n\ndata: [DONE]\n\n'
    )

    def handle(request):
        assert request.extensions["timeout"]["read"] == TIMEOUT_SECONDS
        assert json.loads(request.content)["stream"] is True
        return httpx.Response(
            200, content=body.encode(), headers={"content-type": "text/event-stream"}
        )

    visible = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        result = await deepseek(client).invoke(
            request_for(tools=(TOOL,)),
            on_text=visible.append,
            timeout_seconds=TIMEOUT_SECONDS,
        )
    assert visible == ["查词"]
    assert result.message.tool_calls[0].arguments == {"word": "书"}
    assert result.usage.total_tokens == 19


async def test_direct_stream_requires_explicit_capability():
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: pytest.fail("unexpected dispatch"))
    ) as client:
        with pytest.raises(ModelCapabilityError):
            await deepseek(client).invoke(
                request_for("unknown"), on_text=lambda _: None, timeout_seconds=1
            )


async def test_incomplete_deepseek_stream_preserves_transport_failure():
    body = 'data: {"choices":[{"index":0,"delta":{"content":"草稿"},"finish_reason":null}]}\n\n'
    transport = httpx.MockTransport(
        lambda _: httpx.Response(200, content=body.encode())
    )
    visible = []
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(LLMConnectionError, match="closed before completion"):
            await deepseek(client).invoke(
                request_for(), on_text=visible.append, timeout_seconds=TIMEOUT_SECONDS
            )
    assert visible == ["草稿"]


class FakeAdapter:
    def __init__(self, *script: ModelResponse | Exception):
        self._script = deque(script)
        self.requests: list[ModelRequest] = []

    def capabilities(self, model: str) -> ModelCapabilities:
        return PROFILE if model == MODEL else ModelCapabilities()

    def count_input_tokens(self, request: ModelRequest) -> InputTokenCount:
        return InputTokenCount(
            tokens=len(request.messages) + len(request.tools), precision="exact"
        )

    async def invoke(
        self, request: ModelRequest, *, timeout_seconds: float, on_text=None
    ) -> ModelResponse:
        self.requests.append(request)
        item = self._script.popleft()
        if isinstance(item, Exception):
            raise item
        return item


async def exercise_roundtrip(adapter: ModelAdapter, model: str):
    plain_request = request_for(model, prompt="阅读术语校验。请仅回复 READY。")
    plain = await adapter.invoke(plain_request, timeout_seconds=TIMEOUT_SECONDS)
    assert plain.finish_reason == "stop" and plain.message.content

    question = request_for(
        model,
        tools=(TOOL,),
        prompt=("先调用 lookup_word，参数 word 为 alpha。工具返回后，只回复工具结果。"),
    )
    decision = await adapter.invoke(question, timeout_seconds=TIMEOUT_SECONDS)
    assert decision.finish_reason == "tool_calls"
    results = []
    for call in decision.message.tool_calls:
        assert call.name == TOOL.name and call.arguments.get("word") == "alpha"
        results.append(tool_message(call.provider_call_id, "ALPHA-TEST"))
    followup = ModelRequest(
        model=question.model,
        messages=(*question.messages, decision.message, *results),
        tools=question.tools,
        max_output_tokens=question.max_output_tokens,
    )
    answer = await adapter.invoke(followup, timeout_seconds=TIMEOUT_SECONDS)
    assert (
        answer.finish_reason == "stop"
        and "ALPHA-TEST" in answer.message.content.upper()
    )
    return (plain_request, plain), (question, decision), (followup, answer)


async def test_fake_adapter_can_script_calls_usage_and_errors():
    assistant = ModelResponse(
        finish_reason=FinishReason.STOP,
        message=ModelMessage(role="assistant", content="READY"),
    )
    call = ModelToolCall(
        provider_call_id="fake_1", name=TOOL.name, arguments={"word": "alpha"}
    )
    decision = ModelResponse(
        finish_reason=FinishReason.TOOL_CALLS,
        message=ModelMessage(role="assistant", tool_calls=(call,)),
    )
    final = ModelResponse(
        finish_reason=FinishReason.STOP,
        message=ModelMessage(role="assistant", content="ALPHA-TEST"),
    )
    adapter = FakeAdapter(assistant, decision, final, LLMTimeoutError())
    exchanges = await exercise_roundtrip(adapter, MODEL)
    assert all(response.usage is None for _, response in exchanges)
    assert adapter.requests[2].messages[-1].tool_call_id == "fake_1"
    with pytest.raises(LLMTimeoutError):
        await adapter.invoke(request_for(), timeout_seconds=TIMEOUT_SECONDS)


async def test_deepseek_roundtrip_maps_multiple_calls_wire_ids_and_usage():
    sent = []
    responses = deque(
        [
            chat_response(
                "stop",
                content="READY",
                usage={"prompt_tokens": 12, "completion_tokens": 1, "total_tokens": 13},
            ),
            chat_response(
                "tool_calls", calls=[wire_call("call_1"), wire_call("call_2")]
            ),
            chat_response("stop", content="ALPHA-TEST", usage={"completion_tokens": 4}),
        ]
    )

    def handle(request):
        assert str(request.url) == "https://api.deepseek.com/chat/completions"
        sent.append(json.loads(request.content))
        return responses.popleft()

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        (_, plain), (_, decision), (_, answer) = await exercise_roundtrip(
            deepseek(client), MODEL
        )
    assert plain.usage == ModelUsage(input_tokens=12, output_tokens=1, total_tokens=13)
    assert decision.message.content is None and decision.usage is None
    assert answer.usage == ModelUsage(output_tokens=4)
    assert sent[0]["model"] == MODEL and sent[0]["max_tokens"] == 128
    assert sent[0]["thinking"] == {"type": "disabled"}
    assert "tools" not in sent[0]
    assert sent[1]["tools"][0]["function"]["parameters"] == TOOL.input_schema
    assert sent[2]["messages"][1]["tool_calls"] == [
        wire_call("call_1"),
        wire_call("call_2"),
    ]
    assert [item["tool_call_id"] for item in sent[2]["messages"][2:]] == [
        "call_1",
        "call_2",
    ]


@pytest.mark.parametrize(
    "raw", ["{", "[]", "null", '{"a":1,"a":2}', '{"a":NaN}', '{"a":1e1000}']
)
async def test_invalid_tool_arguments_raise_a_distinct_error(raw):
    response = chat_response("tool_calls", calls=[wire_call(arguments=raw)])
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: response)
    ) as client:
        with pytest.raises(InvalidToolArguments, match="not a valid JSON object"):
            await deepseek(client).invoke(
                request_for(tools=(TOOL,)), timeout_seconds=TIMEOUT_SECONDS
            )


async def test_truncation_keeps_usage_and_never_returns_a_partial_tool_call():
    response = chat_response(
        "length",
        calls=[{"function": {"arguments": "{"}}],
        usage={"completion_tokens": 128},
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: response)
    ) as client:
        result = await deepseek(client).invoke(
            request_for(tools=(TOOL,)), timeout_seconds=TIMEOUT_SECONDS
        )
    assert result.finish_reason == "length" and result.message.tool_calls == ()
    assert result.usage.output_tokens == 128


@pytest.mark.parametrize(
    "response",
    [
        chat_response("stop", content=" "),
        chat_response("tool_calls", calls=[]),
        chat_response("tool_calls", calls=[wire_call(), wire_call()]),
        chat_response("content_filter", content=""),
        httpx.Response(200, content="not JSON"),
    ],
)
async def test_invalid_model_output(response):
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: response)
    ) as client:
        with pytest.raises(InvalidModelOutput):
            await deepseek(client).invoke(
                request_for(tools=(TOOL,)), timeout_seconds=TIMEOUT_SECONDS
            )


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        (httpx.Response(401), ModelAuthenticationError),
        (httpx.Response(403), ModelAuthenticationError),
        (httpx.Response(503), ModelServiceError),
        (httpx.ConnectError("connect"), LLMConnectionError),
        (httpx.ReadTimeout("read"), LLMTimeoutError),
        (httpx.Response(429, headers={"Retry-After": "7"}), LLMRateLimitError),
    ],
)
async def test_transport_error_classification(failure, expected):
    def handle(_):
        if isinstance(failure, Exception):
            raise failure
        return failure

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(expected) as error:
            await deepseek(client).invoke(
                request_for(), timeout_seconds=TIMEOUT_SECONDS
            )
    if expected is LLMRateLimitError:
        assert error.value.retry_after_seconds == 7


async def test_caller_cancellation_propagates_to_transport():
    entered = asyncio.Event()
    exited = asyncio.Event()

    async def handle(_):
        entered.set()
        try:
            await asyncio.Future()
        finally:
            exited.set()

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        task = asyncio.create_task(
            deepseek(client).invoke(request_for(), timeout_seconds=TIMEOUT_SECONDS)
        )
        await asyncio.wait_for(entered.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert exited.is_set()


async def test_counts_schema_and_multibyte_text_and_checks_capabilities():
    async with httpx.AsyncClient() as unused:
        adapter = deepseek(unused)
        baseline = adapter.count_input_tokens(request_for())
        with_tools = adapter.count_input_tokens(request_for(tools=(TOOL,)))
        assert (
            with_tools.tokens > baseline.tokens and with_tools.precision == "estimated"
        )
        long_tool = TOOL.model_copy(
            update={
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "word": {"type": "string", "description": "术语示例" * 240}
                    },
                }
            }
        )
        assert (
            adapter.count_input_tokens(request_for(tools=(long_tool,))).tokens
            > with_tools.tokens + 2000
        )
        assert (
            adapter.count_input_tokens(request_for(prompt="哲学阅读" * 10)).tokens
            > baseline.tokens
        )
        assert adapter.capabilities(MODEL) == PROFILE
        assert adapter.capabilities("deepseek-flash").supports_tools is True
        assert adapter.capabilities("unknown").context_window is None
        assert adapter.count_input_tokens(request_for("unknown")).tokens > 0
        with pytest.raises(InvalidModelRequest):
            adapter.count_input_tokens(request_for("unknown", tools=(TOOL,)))
        too_large = request_for().model_copy(update={"max_output_tokens": 384001})
        with pytest.raises(InvalidModelRequest):
            adapter.count_input_tokens(too_large)


def test_call_groups_require_paired_results_before_sending_next_request():
    call = ModelToolCall(provider_call_id="call_1", name=TOOL.name, arguments={})
    user = ModelMessage(role="user", content="test")
    assistant = ModelMessage(role="assistant", tool_calls=(call,))
    with pytest.raises(ValidationError, match="must have results"):
        ModelRequest(model=MODEL, messages=(user, assistant), max_output_tokens=32)
    with pytest.raises(ValidationError, match="no matching pending call"):
        ModelRequest(
            model=MODEL,
            messages=(user, assistant, tool_message("call_2", "test")),
            max_output_tokens=32,
        )
