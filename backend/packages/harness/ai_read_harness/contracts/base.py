import json
from collections.abc import Sequence

from pydantic import BaseModel, ConfigDict, JsonValue


class Contract(BaseModel):
    """Strict data contract. Frozen fields do not make nested JSON immutable."""

    model_config = ConfigDict(strict=True, frozen=True, extra="forbid", allow_inf_nan=False)


def canonical_json(value: JsonValue) -> str:
    """Stable JSON for identity and replay. Preserve array order and scalar types."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def same_contracts(left: Sequence[Contract], right: Sequence[Contract]) -> bool:
    """Compare ordered snapshots without Python's false == 0 coercion."""
    return len(left) == len(right) and all(
        type(a) is type(b)
        and canonical_json(a.model_dump(mode="json")) == canonical_json(b.model_dump(mode="json"))
        for a, b in zip(left, right, strict=True)
    )
