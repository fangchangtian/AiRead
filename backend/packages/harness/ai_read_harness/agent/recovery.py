"""A single immutable Agent configuration and execution identity per Run."""

from typing import Protocol, Self

from pydantic import model_validator

from ai_read_harness.checkpoints import CheckpointRef, RecoveryIncompatible
from ai_read_harness.checkpoints.snapshots import RecoverySnapshot
from ai_read_harness.contracts import Identifier, JSONObject, canonical_json
from ai_read_harness.run.models import UTCTime

from .config import AgentConfig, config_snapshot, restore_config
from .identity import RecoveryIdentity, identity_digests


class AgentRecoverySnapshot(RecoverySnapshot):
    config_snapshot: JSONObject
    recovery_identity: RecoveryIdentity
    identity_digests: dict[str, str]

    @classmethod
    def create(
        cls,
        *,
        run_id: Identifier,
        created_at: UTCTime,
        config: AgentConfig,
        identity: RecoveryIdentity,
    ) -> Self:
        return cls._seal(
            run_id=run_id,
            created_at=created_at,
            config_snapshot=config_snapshot(config),
            recovery_identity=identity,
            identity_digests=identity_digests(identity),
        )

    @model_validator(mode="after")
    def check_identity(self) -> Self:
        config = restore_config(self.config_snapshot)
        identity = self.recovery_identity
        if (
            canonical_json(config_snapshot(config))
            != canonical_json(self.config_snapshot)
            or canonical_json(
                config.model_dump(mode="json", exclude={"model_settings"})
            )
            != canonical_json(identity.config)
            or config.model_settings != identity.model.settings
            or tuple(sorted(identity.tools)) != config.allowed_tools
            or self.identity_digests != identity_digests(identity)
        ):
            raise ValueError("Inconsistent Agent configuration or recovery identity")
        return self

    def require_compatible(self, identity: RecoveryIdentity) -> None:
        checked = self.read(self.model_dump_json(), run_id=self.run_id)
        current = identity_digests(identity)
        changed = [
            key
            for key, value in checked.identity_digests.items()
            if current.get(key) != value
        ]
        if changed:
            raise RecoveryIncompatible(
                "Changed Agent identity partitions: " + ", ".join(changed)
            )


class AgentRecoveryRepository(Protocol):
    async def record_before_entry(
        self, *, position: CheckpointRef, identity: RecoveryIdentity
    ) -> None: ...

    async def load(self) -> AgentRecoverySnapshot | None: ...
    async def commit(
        self, *, config: AgentConfig, identity: RecoveryIdentity
    ) -> AgentRecoverySnapshot: ...
