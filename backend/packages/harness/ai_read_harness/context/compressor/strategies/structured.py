import json
from collections.abc import Mapping
from dataclasses import replace

from ai_read_harness.context.contracts import ContextCandidate, ToolInteraction
from ai_read_harness.models import ModelMessage


def _project_result(
    message: ModelMessage, tool_name: str, fields: tuple[str, ...]
) -> ModelMessage:
    if not message.content or not fields:
        return message
    try:
        payload = json.loads(message.content)
    except (ValueError, RecursionError):
        return message
    if (
        not isinstance(payload, dict)
        or payload.keys() != {"output"}
        or not isinstance(payload["output"], dict)
    ):
        return message
    output = payload["output"]
    kept = {key: output[key] for key in fields if key in output}
    if not kept or len(kept) == len(output):
        return message
    projected = json.dumps(
        {"output": kept, "projection": {"source": tool_name, "status": "succeeded"}},
        ensure_ascii=False,
    )
    if len(projected.encode("utf-8", "surrogatepass")) >= len(
        message.content.encode("utf-8", "surrogatepass")
    ):
        return message
    return message.model_copy(update={"content": projected})


def project_tool_candidate(
    candidate: ContextCandidate,
    fields_by_tool: Mapping[str, tuple[str, ...]],
) -> ContextCandidate:
    interaction = candidate.payload
    if not isinstance(interaction, ToolInteraction) or not interaction.call_ids:
        return candidate
    assistant, *results = interaction.messages
    names = {call.provider_call_id: call.name for call in assistant.tool_calls}
    projected = []
    for message in results:
        name = names.get(message.tool_call_id or "", "")
        projected.append(_project_result(message, name, fields_by_tool.get(name, ())))
    if projected == results:
        return candidate
    return replace(
        candidate, payload=replace(interaction, messages=(assistant, *projected))
    )
