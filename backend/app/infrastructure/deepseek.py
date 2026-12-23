"""DeepSeek Chat Completions transport, model adapter."""

import asyncio
import json
import math
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, JsonValue, TypeAdapter, ValidationError

from ai_read_harness.contracts import JSONObject
from ai_read_harness.exceptions import ModelError
from ai_read_harness.models.exceptions import (
    ModelAuthenticationError,
    ModelCapabilityError,
    ModelServiceError,
    InvalidModelOutput,
    InvalidModelRequest,
    InvalidToolArguments,
    LLMConnectionError,
    LLMRateLimitError,
    LLMTimeoutError,
)
from ai_read_harness.models import (
    FinishReason,
    InputTokenCount,
    ModelCapabilities,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ModelToolCall,
    ModelUsage,
)
from pydantic import SecretStr


class DeepSeekConfig(BaseModel):
    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)
    api_key: SecretStr
    base_url: Literal["https://api.deepseek.com"] = "https://api.deepseek.com"


def _retry_after(value: str | None) -> float | None:
    if not value:
        return None
    if value.isascii() and value.isdigit() and len(value) <= 10:
        return float(value)
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is not None:
            return max(0.0, (date - datetime.now(UTC)).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return None
    return None


class ChatFunction(BaseModel):
    model_config = ConfigDict(strict=True)
    name: str
    arguments: str


class ChatToolCall(BaseModel):
    model_config = ConfigDict(strict=True)
    id: str
    type: Literal["function"]
    function: ChatFunction


class ChatMessage(BaseModel):
    model_config = ConfigDict(strict=True)
    role: Literal["assistant"] = "assistant"
    content: str | None = None
    tool_calls: JsonValue = None


class ChatChoice(BaseModel):
    model_config = ConfigDict(strict=True)
    finish_reason: str
    message: ChatMessage


class ChatResponse(BaseModel):
    model_config = ConfigDict(strict=True)
    choices: list[ChatChoice]
    usage: JsonValue = None


_CHAT_TOOL_CALLS = TypeAdapter(list[ChatToolCall])


def _model_usage(raw: JsonValue) -> ModelUsage | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise InvalidModelOutput("Model usage must be an object")
    try:
        return ModelUsage(
            input_tokens=raw.get("prompt_tokens"),
            output_tokens=raw.get("completion_tokens"),
            total_tokens=raw.get("total_tokens"),
        )
    except ValidationError as error:
        raise InvalidModelOutput("Invalid model usage") from error


async def _post_chat(
    client: httpx.AsyncClient,
    config: DeepSeekConfig,
    payload: dict,
    *,
    timeout: float,
    on_text: Callable[[str], None] | None = None,
) -> ChatResponse:
    try:
        base = httpx.URL(config.base_url.strip())
        key = config.api_key.get_secret_value().strip()
        if (
            base.scheme not in {"http", "https"}
            or not base.host
            or base.userinfo
            or base.query
            or base.fragment
            or not key
            or not key.isascii()
            or any(char.isspace() for char in key)
            or not payload["model"]
        ):
            raise ModelError("Invalid model configuration")
        path = base.raw_path.rstrip(b"/")
        if not path.endswith(b"/chat/completions"):
            path += b"/chat/completions"
        async with asyncio.timeout(timeout):
            if on_text is not None:
                async with client.stream(
                    "POST",
                    base.copy_with(raw_path=path),
                    timeout=timeout,
                    json={
                        **payload,
                        "stream": True,
                        "stream_options": {"include_usage": True},
                    },
                    headers={"Authorization": f"Bearer {key}"},
                ) as response:
                    if response.status_code == 429:
                        raise LLMRateLimitError(
                            retry_after_seconds=_retry_after(
                                response.headers.get("retry-after")
                            )
                        )
                    response.raise_for_status()
                    return await _read_stream(response, on_text)
            response = await client.post(
                base.copy_with(raw_path=path),
                json=payload,
                headers={"Authorization": f"Bearer {key}"},
                timeout=timeout,
            )
            if response.status_code == 429:
                raise LLMRateLimitError(
                    retry_after_seconds=_retry_after(
                        response.headers.get("retry-after")
                    )
                )
            response.raise_for_status()
            return ChatResponse.model_validate_json(response.content)
    except (TimeoutError, httpx.TimeoutException) as error:
        raise LLMTimeoutError() from error
    except httpx.RequestError as error:
        raise LLMConnectionError("Model transport failed") from error
    except httpx.HTTPStatusError as error:
        status = error.response.status_code
        if status in (401, 403):
            raise ModelAuthenticationError("Model access denied") from error
        if 500 <= status < 600:
            raise ModelServiceError("Model service failed") from error
        raise ModelError("Model request failed") from error
    except httpx.InvalidURL as error:
        raise ModelError("Model request failed") from error
    except ValidationError as error:
        raise InvalidModelOutput() from error


async def _read_stream(
    response: httpx.Response, on_text: Callable[[str], None]
) -> ChatResponse:
    content, fields = [], []
    calls = {}
    reason = usage = None
    try:
        async for line in response.aiter_lines():
            if line.startswith("data:"):
                fields.append(line[5:].lstrip(" "))
            if line or not fields:
                continue
            data = "\n".join(fields)
            fields.clear()
            if data == "[DONE]":
                if reason is None:
                    raise InvalidModelOutput("Stream ended without a finish reason")
                message = {
                    "content": "".join(content),
                    "tool_calls": [calls[i] for i in sorted(calls)] or None,
                }
                return ChatResponse.model_validate(
                    {
                        "choices": [{"finish_reason": reason, "message": message}],
                        "usage": usage,
                    }
                )
            chunk = json.loads(data)
            if chunk.get("usage") is not None:
                usage = chunk["usage"]
            choices = chunk["choices"]
            if not choices:
                continue
            if len(choices) != 1 or choices[0]["index"] != 0 or reason is not None:
                raise InvalidModelOutput("Unexpected streamed choice")
            choice = choices[0]
            delta = choice["delta"]
            fragment = delta.get("content")
            if fragment:
                if not isinstance(fragment, str):
                    raise InvalidModelOutput("Invalid streamed text")
                content.append(fragment)
                on_text(fragment)
            for part in delta.get("tool_calls") or ():
                index = part["index"]
                if type(index) is not int or index < 0:
                    raise InvalidModelOutput("Invalid tool call index")
                call = calls.setdefault(
                    index,
                    {
                        "id": "",
                        "type": "function",
                        "function": {"name": "", "arguments": ""},
                    },
                )
                if part.get("type") not in (None, "function"):
                    raise InvalidModelOutput("Unsupported streamed tool type")
                call["id"] += part.get("id") or ""
                function = part.get("function") or {}
                for key in ("name", "arguments"):
                    call["function"][key] += function.get(key) or ""
            reason = choice.get("finish_reason")
    except (ValueError, KeyError, AttributeError, TypeError) as error:
        raise InvalidModelOutput("Invalid chat stream") from error
    raise LLMConnectionError("Model stream closed before completion")


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _unique_keys(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate keys in model arguments")
    return result


def _tool_arguments(raw: str) -> JSONObject:
    try:
        value = json.loads(raw, object_pairs_hook=_unique_keys)
        if not isinstance(value, dict):
            raise ValueError("Model arguments must be a JSON object")
        _json(value).encode(
            "utf-8"
        )  # Reject non-finite numbers and unpaired surrogates.
        return value
    except (ValueError, RecursionError) as error:
        raise InvalidToolArguments(
            "Tool arguments are not a valid JSON object"
        ) from error


def _wire_message(message: ModelMessage) -> dict:
    wire = {"role": message.role, "content": message.content}
    if message.tool_call_id is not None:
        wire["tool_call_id"] = message.tool_call_id
    if message.tool_calls:
        wire["tool_calls"] = [
            {
                "id": call.provider_call_id,
                "type": "function",
                "function": {
                    "name": call.name,
                    "arguments": _json(call.arguments),
                },
            }
            for call in message.tool_calls
        ]
    return wire


# https://api-docs.deepseek.com/quick_start/pricing/
_SITE_INPUT_LIMIT = 20_000
_SITE_OUTPUT_LIMIT = 4096
_V4_CAPABILITIES = ModelCapabilities(
    context_window=1_000_000,
    supports_tools=True,
    max_output_tokens=384_000,
    supports_streaming=True,
)
_OFFICIAL_MODELS = {
    name: _V4_CAPABILITIES
    for name in ("deepseek-flash", "deepseek-v4-flash", "deepseek-v4-pro")
}


def _official_profiles(config: DeepSeekConfig) -> Mapping[str, ModelCapabilities]:
    return (
        _OFFICIAL_MODELS
        if config.base_url.strip().rstrip("/")
        in {
            "https://api.deepseek.com",
            "https://api.deepseek.com/v1",
        }
        else {}
    )


class DeepSeekModelAdapter:
    @property
    def behavior(self):
        from ai_read_harness.models import ModelBehavior

        return ModelBehavior(
            provider="deepseek",
            behavior_version="1",
            counting_version="1",
            generation={"thinking": {"type": "disabled"}},
        )

    def __init__(
        self,
        client: httpx.AsyncClient,
        config: DeepSeekConfig,
        *,
        reserve,
        site_flash: bool = False,
    ) -> None:
        self._client = client
        self._config = config
        self._profiles = _official_profiles(config)
        self._reserve = reserve
        self._site_flash = site_flash

    def capabilities(self, model: str) -> ModelCapabilities:
        caps = self._profiles.get(model) or ModelCapabilities()
        if self._site_flash and caps.context_window is not None:
            # Include the reading agent's output reservation in the total window.
            return caps.model_copy(
                update={
                    "context_window": min(
                        caps.context_window, _SITE_INPUT_LIMIT + _SITE_OUTPUT_LIMIT
                    ),
                    "max_output_tokens": _SITE_OUTPUT_LIMIT,
                }
            )
        return caps

    def _payload(self, request: ModelRequest) -> dict:
        capabilities = self.capabilities(request.model)
        has_tool_messages = any(
            message.tool_calls or message.tool_call_id for message in request.messages
        )
        if (
            request.tools or has_tool_messages
        ) and capabilities.supports_tools is not True:
            raise ModelCapabilityError(
                "Tool calling requires an explicit model capability"
            )
        limit = capabilities.max_output_tokens
        if limit is not None and request.max_output_tokens > limit:
            raise InvalidModelRequest(
                "Requested output exceeds the model's output limit"
            )
        return {
            "model": request.model,
            "messages": [_wire_message(message) for message in request.messages],
            "max_tokens": request.max_output_tokens,
            **self.behavior.generation,
            **(
                {
                    "tools": [
                        {
                            "type": "function",
                            "function": {
                                "name": tool.name,
                                "description": tool.description,
                                "parameters": tool.input_schema,
                            },
                        }
                        for tool in request.tools
                    ]
                }
                if request.tools
                else {}
            ),
        }

    def _encode_request(self, request: ModelRequest) -> tuple[dict, int]:
        try:
            payload = self._payload(request)
            return payload, len(_json(payload).encode("utf-8"))
        except (ValueError, RecursionError) as error:
            raise InvalidModelRequest(
                "Request contains data that cannot be encoded as JSON"
            ) from error

    def count_input_tokens(self, request: ModelRequest) -> InputTokenCount:
        _, wire_bytes = self._encode_request(request)
        # Use a conservative byte estimate and reserve extra room for server-side framing.
        framing = 32 + 16 * len(request.messages) + 16 * len(request.tools)
        return InputTokenCount(tokens=wire_bytes + framing, precision="estimated")

    async def invoke(
        self,
        request: ModelRequest,
        *,
        timeout_seconds: float,
        on_text: Callable[[str], None] | None = None,
    ) -> ModelResponse:
        if (
            on_text is not None
            and self.capabilities(request.model).supports_streaming is not True
        ):
            raise ModelCapabilityError(
                "Streaming requires an explicit model capability"
            )
        if (
            type(timeout_seconds) not in (float, int)
            or not math.isfinite(timeout_seconds)
            or timeout_seconds <= 0
        ):
            raise InvalidModelRequest("Model timeout must be finite and positive")
        payload, _ = self._encode_request(request)
        if self._site_flash and (
            request.model != "deepseek-flash"
            or request.max_output_tokens > _SITE_OUTPUT_LIMIT
            or self.count_input_tokens(request).tokens > _SITE_INPUT_LIMIT
        ):
            raise InvalidModelRequest("Site Flash request exceeds allowed bounds")
        await self._reserve()
        parsed = await _post_chat(
            self._client,
            self._config,
            payload,
            timeout=timeout_seconds,
            on_text=on_text,
        )
        if len(parsed.choices) != 1:
            raise InvalidModelOutput("Expected exactly one model choice")
        choice = parsed.choices[0]
        try:
            reason = FinishReason(choice.finish_reason)
        except ValueError as error:
            raise InvalidModelOutput(
                "Model did not produce a usable completion"
            ) from error
        try:
            calls = ()
            if (
                reason is not FinishReason.LENGTH
                and choice.message.tool_calls is not None
            ):
                calls = tuple(
                    ModelToolCall(
                        provider_call_id=call.id,
                        name=call.function.name,
                        arguments=_tool_arguments(call.function.arguments),
                    )
                    for call in _CHAT_TOOL_CALLS.validate_python(
                        choice.message.tool_calls
                    )
                )
            if calls and not request.tools:
                raise InvalidModelOutput(
                    "Model called a tool without any tools offered"
                )
            return ModelResponse(
                finish_reason=reason,
                message=ModelMessage(
                    role="assistant",
                    content=choice.message.content or (None if calls else ""),
                    tool_calls=calls,
                ),
                usage=_model_usage(parsed.usage),
            )
        except ValidationError as error:
            raise InvalidModelOutput() from error
