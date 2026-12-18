from pydantic import PositiveInt

from ai_read_harness.contracts import Contract, Identifier, JSONObject


class ModelSettings(Contract):
    model: Identifier
    max_output_tokens: PositiveInt


class ModelBehavior(Contract):
    provider: Identifier
    behavior_version: Identifier
    counting_version: Identifier
    generation: JSONObject
