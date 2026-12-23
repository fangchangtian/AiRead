"""Optional per-Attempt collection of projections of completed model requests."""

from typing import Protocol

from ai_read_harness.checkpoints import InvalidCheckpoint, RecoveryResourceMissing
from ai_read_harness.context.recovery import (
    MaterialKey,
    MaterialRecoveryMode,
    MaterialSnapshot,
    digest,
)
from ai_read_harness.contracts import JSONObject
from ai_read_harness.models import ModelRequest
from .config import PolicyIdentity


class RequestReceipts(Protocol):
    identity: PolicyIdentity

    def project(self, request: ModelRequest) -> JSONObject: ...
    def restore(self, records: tuple[JSONObject, ...]) -> None: ...


def _key(materials, step, policy):
    return MaterialKey(
        run_id=materials.context.run_id,
        model_step=step,
        provider_name="harness.request_receipt",
        provider_input_fingerprint=digest(policy.identity.model_dump(mode="json")),
    )


async def record_request(materials, step, policy, request):
    payload = policy.project(request)
    snapshot = MaterialSnapshot.create(
        key=_key(materials, step, policy),
        mode=MaterialRecoveryMode.SNAPSHOT,
        provider_version="1",
        payload=payload,
        content_digest=digest(payload),
    )
    if (await materials.commit(snapshot)).snapshot_digest != snapshot.snapshot_digest:
        raise InvalidCheckpoint("Conflicting model request receipt")


async def restore_requests(materials, steps, policy):
    records = []
    for step in range(1, steps + 1):
        snapshot = await materials.load(_key(materials, step, policy))
        if snapshot is None:
            raise RecoveryResourceMissing("Missing model request receipt")
        if (
            snapshot.provider_version != "1"
            or snapshot.mode != MaterialRecoveryMode.SNAPSHOT
        ):
            raise InvalidCheckpoint("Incompatible model request receipt")
        records.append(snapshot.payload)
    policy.restore(tuple(records))
