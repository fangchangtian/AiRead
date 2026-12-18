import pytest
from pydantic import ValidationError

from ai_read_harness.contracts import Contract, Identifier, JSONObject, NonnegativeInt


class Sample(Contract):
    name: Identifier
    count: NonnegativeInt
    payload: JSONObject


def test_shared_contract_json_round_trip_and_frozen_fields():
    data = {"name": "book-1", "count": 0, "payload": {"items": [False, 0, None, {"text": "章节"}]}}
    sample = Sample.model_validate(data)
    restored = Sample.model_validate_json(sample.model_dump_json())
    assert restored.model_dump(mode="json") == data
    assert restored.payload["items"][0] is False
    assert type(restored.payload["items"][1]) is int
    with pytest.raises(ValidationError, match="frozen_instance"):
        sample.count = 1


@pytest.mark.parametrize("invalid", [
    {"name": ""}, {"name": "two words"}, {"count": -1}, {"count": True}, {"count": "1"},
    {"extra": 1}, {"payload": []}, {"payload": {"value": float("inf")}},
])
def test_shared_contract_rejects_invalid_data(invalid):
    with pytest.raises(ValidationError):
        Sample.model_validate({"name": "book", "count": 0, "payload": {}} | invalid)
