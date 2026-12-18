"""Stable logical tool IDs across worker attempts."""

from uuid import NAMESPACE_URL, uuid5

from pydantic import TypeAdapter

from ai_read_harness.contracts import Identifier

_RUN_ID = TypeAdapter(Identifier)


def tool_execution_id(run_id: Identifier, step: int, index: int) -> str:
    _RUN_ID.validate_python(run_id, strict=True)
    return str(uuid5(NAMESPACE_URL, f"{run_id}:{step}:{index}"))
