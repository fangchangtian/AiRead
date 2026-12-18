from collections.abc import Awaitable, Callable
from typing import Protocol

from ai_read_harness.contracts import Contract, Identifier, JSONObject
from ai_read_harness.models import InputTokenCount, ModelRequest

from .contracts import ContextCall
from .recovery import MaterialRecovery
from .results import ContextBuildResult


class ContextIdentity(Contract):
    strategy_name: Identifier
    strategy_version: Identifier
    pipeline_version: Identifier
    configuration: JSONObject


class ContextBuilder(Protocol):
    @property
    def strategy_name(self) -> str: ...
    @property
    def strategy_version(self) -> str: ...
    @property
    def pipeline_version(self) -> str: ...
    def recovery_identity(self) -> "ContextIdentity": ...
    async def build(
        self,
        call: ContextCall,
        *,
        count_input_tokens: Callable[[ModelRequest], InputTokenCount],
        ensure_active: Callable[[], Awaitable[None]],
        material_recovery: "MaterialRecovery | None" = None,
    ) -> "ContextBuildResult": ...
