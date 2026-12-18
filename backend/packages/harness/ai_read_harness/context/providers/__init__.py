import asyncio
from copy import deepcopy
from dataclasses import dataclass, field, replace
from sys import float_info
from time import perf_counter
from types import MappingProxyType
from typing import Callable, Generic, Mapping, Protocol, TypeVar

from pydantic import TypeAdapter

from ai_read_harness.checkpoints import (
    CheckpointConflict,
    RecoveryIncompatible,
    RecoveryResourceMissing,
)
from ai_read_harness.contracts import JSONObject
from ai_read_harness.exceptions import (
    ContextError,
    ExecutionTimeoutError,
    RunControlError,
)
from ai_read_harness.run.deadline import effective_deadline, is_expired

from ..contracts import ContextCall, ContextCandidate, ProviderReport
from ..recovery import (
    MaterialCodec,
    MaterialKey,
    MaterialRecoveryMode,
    MaterialSnapshot,
    digest,
)

_payload_adapter = TypeAdapter(JSONObject)
T = TypeVar("T")
C = TypeVar("C")


@dataclass(frozen=True, slots=True, eq=False)
class ContextKey(Generic[T]):
    name: str
    value_type: type | tuple[type, ...]


@dataclass(frozen=True, slots=True)
class ProviderInputs:
    _values: Mapping

    def read(self, key: ContextKey[T]) -> T:
        return deepcopy(self._values[key])

    def has(self, key):
        return key in self._values


@dataclass(frozen=True, slots=True)
class ProviderResult:
    outputs: Mapping = field(default_factory=dict)
    candidates: tuple[ContextCandidate, ...] = ()
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class VersionedProviderResult:
    result: ProviderResult
    reference: JSONObject


class VersionedProvider(Protocol[C]):
    async def provide_versioned(
        self, call: C, inputs: ProviderInputs
    ) -> VersionedProviderResult: ...
    async def restore_versioned(
        self, call: C, inputs: ProviderInputs, reference: JSONObject
    ) -> ProviderResult: ...


class MaterialAuthorizer(Protocol[C]):
    version: str

    async def authorize(
        self, call: C, inputs: ProviderInputs, key: MaterialKey
    ) -> None: ...


class ContextProvider(Protocol[C]):
    async def provide(self, call: C, inputs: ProviderInputs) -> ProviderResult: ...


@dataclass(frozen=True, slots=True)
class ProviderSpec(Generic[C]):
    name: str
    provider: ContextProvider[C] | VersionedProvider[C] | Callable
    outputs: tuple[ContextKey, ...] = ()
    inputs: tuple[ContextKey, ...] = ()
    required: bool = True
    timeout_seconds: float | None = None
    skip_if: Callable | None = None
    recoverable_errors: tuple[type[Exception], ...] = ()
    mode: MaterialRecoveryMode | None = None
    version: str = "1"
    codec: MaterialCodec | None = None
    fingerprint: Callable | None = None
    run_scoped: bool = False
    public_material: bool = False
    authorizer: MaterialAuthorizer[C] | None = None


@dataclass(frozen=True, slots=True)
class CollectionResult(ProviderInputs):
    candidates: tuple[ContextCandidate, ...]
    reports: tuple[ProviderReport, ...]


def isolate(call):
    if isinstance(call, ContextCall):
        return replace(call)
    return call


def validate_result(spec, result):
    if not isinstance(result, ProviderResult) or set(result.outputs) != set(
        spec.outputs
    ):
        raise ContextError("Provider output contract mismatch")
    if any(not isinstance(v, k.value_type) for k, v in result.outputs.items()):
        raise ContextError("Invalid provider output type")
    if any(not isinstance(c, ContextCandidate) for c in result.candidates):
        raise ContextError("Invalid provider candidate")
    return ProviderResult(
        {k: deepcopy(v) for k, v in result.outputs.items()},
        deepcopy(tuple(result.candidates)),
        result.reason,
    )


class ContextCollector:
    def __init__(self, providers, concurrency=1):
        self.plan = tuple(providers)
        self.concurrency = concurrency
        if type(concurrency) is not int or concurrency < 1:
            raise ContextError("Invalid concurrency")
        keys = set()
        guaranteed = set()
        names = set()
        for p in self.plan:
            if (
                not p.name.strip()
                or p.name in names
                or not set(p.inputs) <= (guaranteed if p.required else keys)
            ):
                raise ContextError("Duplicate name or unresolved provider dependencies")
            if p.timeout_seconds is not None and (
                type(p.timeout_seconds) not in (float, int)
                or not 0 < p.timeout_seconds <= float_info.max
            ):
                raise ContextError("Invalid provider timeout")
            if p.mode not in (None, MaterialRecoveryMode.REFRESH) and (
                not p.codec or not p.fingerprint
            ):
                raise ContextError(
                    "Material codec and stable input fingerprint required"
                )
            if p.mode in (
                MaterialRecoveryMode.SNAPSHOT,
                MaterialRecoveryMode.VERSIONED,
            ):
                if type(p.public_material) is not bool or p.public_material == (
                    p.authorizer is not None
                ):
                    raise ContextError(
                        "Declare public material or supply a material authorizer"
                    )
                if p.authorizer is not None and (
                    not callable(getattr(p.authorizer, "authorize", None))
                    or not isinstance(getattr(p.authorizer, "version", None), str)
                    or not p.authorizer.version.strip()
                ):
                    raise ContextError("A versioned material authorizer is required")
                if p.mode is MaterialRecoveryMode.VERSIONED and not all(
                    callable(getattr(p.provider, m, None))
                    for m in ("provide_versioned", "restore_versioned")
                ):
                    raise ContextError("VERSIONED requires a VersionedProvider")
            elif p.authorizer is not None or p.public_material:
                raise ContextError("Material authorization requires a persisted mode")
            if p.mode is not None and not isinstance(p.mode, MaterialRecoveryMode):
                raise ContextError("Invalid provider recovery mode")
            if any(
                t in (BaseException, Exception) or not issubclass(t, Exception)
                for t in p.recoverable_errors
            ):
                raise ContextError("Declare specific recoverable faults")
            names.add(p.name)
            for key in p.outputs:
                if not key.name or any(k.name == key.name for k in keys):
                    raise ContextError("Duplicate key")
                keys.add(key)
                if p.required:
                    guaranteed.add(key)
        self.keys = frozenset(keys)
        self.guaranteed = frozenset(guaranteed)

    async def collect(
        self,
        call,
        *,
        exports=(),
        required_outputs=(),
        deadline=None,
        ensure_active=None,
        material_recovery=None,
    ):
        if (
            not set(exports) <= self.keys
            or not set(required_outputs) <= self.guaranteed
        ):
            raise ContextError("Unavailable export")
        values = {}
        results = {}
        ids = set()
        loop = asyncio.get_running_loop()

        async def active():
            if ensure_active:
                await ensure_active()
            if is_expired(deadline=deadline, now=loop.time()):
                raise ExecutionTimeoutError()

        async def run(p):
            await active()
            local = isolate(call)
            inputs = ProviderInputs(
                MappingProxyType(
                    {k: deepcopy(values[k]) for k in p.inputs if k in values}
                )
            )
            start = perf_counter()

            def report(status, reason=None, n=0):
                return ProviderReport(
                    p.name, status, n, (perf_counter() - start) * 1000, reason
                )

            skip = (
                "dependency_unavailable"
                if not all(inputs.has(k) for k in p.inputs)
                else p.skip_if(local, inputs)
                if p.skip_if
                else None
            )
            if skip is not None:
                if p.required:
                    raise ContextError("Required provider skipped")
                return None, report("skipped", skip)
            saved = key = None
            if p.mode not in (None, MaterialRecoveryMode.REFRESH):
                if material_recovery is None:
                    raise ContextError("Missing material recovery")
                if material_recovery.context != call.run:
                    raise ContextError(
                        "Material recovery belongs to another Run or attempt"
                    )
                key = MaterialKey(
                    run_id=call.run.run_id,
                    model_step=None if p.run_scoped else call.step,
                    provider_name=p.name,
                    provider_input_fingerprint=p.fingerprint(local, inputs),
                )
                await active()
                if p.authorizer is not None:
                    if await p.authorizer.authorize(local, inputs, key) is not None:
                        raise PermissionError(
                            "Material authorization must succeed explicitly"
                        )
                    await active()
                saved = await material_recovery.load(key)
                if saved is not None:
                    saved = MaterialSnapshot.checked(saved.model_dump_json(), key)
                    if saved.mode != p.mode or saved.provider_version != p.version:
                        raise RecoveryIncompatible("Provider mode or version changed")

            def validate_material(row):
                if isinstance(call, ContextCall):
                    from ..candidates import normalize

                    if any(c.kind == "tool_interaction" for c in row.candidates):
                        raise ContextError("Only committed tool interactions allowed")
                    normalize(row.candidates)

            def decode(snapshot):
                row = validate_result(p, p.codec.decode(deepcopy(snapshot.payload)))
                validate_material(row)
                if digest(p.codec.encode(row)) != snapshot.content_digest:
                    raise RecoveryIncompatible("Material codec round trip mismatch")
                return row

            await active()
            if saved and p.mode == MaterialRecoveryMode.SNAPSHOT:
                result = decode(saved)
            else:
                end = effective_deadline(
                    parent_deadline=deadline,
                    timeout_seconds=p.timeout_seconds,
                    now=loop.time(),
                )
                timer = asyncio.timeout_at(end)
                try:
                    if is_expired(deadline=end, now=loop.time()):
                        raise TimeoutError
                    async with timer:
                        if p.mode is MaterialRecoveryMode.VERSIONED:
                            if saved is None:
                                provided = await p.provider.provide_versioned(
                                    local, inputs
                                )
                                if not isinstance(provided, VersionedProviderResult):
                                    raise ContextError("Invalid versioned result")
                                result = provided.result
                                reference = deepcopy(provided.reference)
                            else:
                                result = await p.provider.restore_versioned(
                                    local, inputs, deepcopy(saved.payload)
                                )
                                if result is None:
                                    raise RecoveryResourceMissing(
                                        "Material version unavailable"
                                    )
                                reference = saved.payload
                        else:
                            result = await getattr(p.provider, "provide", p.provider)(
                                local, inputs
                            )
                    if timer.expired() or end is not None and loop.time() >= end:
                        raise TimeoutError
                except (
                    RunControlError,
                    RecoveryResourceMissing,
                    RecoveryIncompatible,
                    PermissionError,
                    ContextError,
                    TypeError,
                    ValueError,
                    AssertionError,
                ):
                    raise
                except TimeoutError:
                    await active()
                    if (
                        saved is not None
                        or p.required
                        or (end is None or loop.time() < end)
                    ):
                        raise
                    return None, report("timed_out", "provider_timeout")
                except p.recoverable_errors as exc:
                    if saved is not None or p.required:
                        raise
                    return None, report("unavailable", type(exc).__name__)
                result = validate_result(p, result)
                validate_material(result)
                if key:
                    await active()
                    payload = _payload_adapter.validate_python(
                        p.codec.encode(result), strict=True
                    )
                    current = MaterialSnapshot.create(
                        key=key,
                        mode=p.mode,
                        provider_version=p.version,
                        payload=reference
                        if p.mode is MaterialRecoveryMode.VERSIONED
                        else payload,
                        content_digest=digest(payload),
                    )
                    await active()
                    if p.mode is MaterialRecoveryMode.SNAPSHOT:
                        decoded = decode(current)
                        await active()
                    accepted = saved or await material_recovery.commit(current)
                    accepted = MaterialSnapshot.checked(accepted.model_dump_json(), key)
                    if (
                        accepted.mode != p.mode
                        or accepted.provider_version != p.version
                    ):
                        raise RecoveryIncompatible("Provider mode or version changed")
                    if p.mode is MaterialRecoveryMode.VERSIONED:
                        if saved and accepted.content_digest != current.content_digest:
                            raise RecoveryIncompatible("Material version drift")
                        if accepted.snapshot_digest != current.snapshot_digest:
                            raise CheckpointConflict("Conflicting material version")
                    else:
                        result = (
                            decoded
                            if current.snapshot_digest == accepted.snapshot_digest
                            else decode(accepted)
                        )
            return result, report(
                "available"
                if result.candidates
                or any(v is not None for v in result.outputs.values())
                else "empty",
                result.reason,
                len(result.candidates),
            )

        async def observed(p):
            start = perf_counter()
            try:
                return await run(p)
            except Exception as exc:
                failed = ProviderReport(
                    p.name,
                    "failed",
                    0,
                    (perf_counter() - start) * 1000,
                    type(exc).__name__,
                )
                exc.add_note(str(failed))
                raise

        pending = list(self.plan)
        done = set()
        while pending:
            batch = [p for p in pending if set(p.inputs) <= done][: self.concurrency]
            tasks = [asyncio.create_task(observed(p)) for p in batch]
            try:
                rows = await asyncio.gather(*tasks)
            except BaseException:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise
            await active()
            for p, (res, rep) in zip(batch, rows, strict=True):
                pending.remove(p)
                done.update(p.outputs)
                if res:
                    for c in res.candidates:
                        if c.candidate_id in ids:
                            raise ContextError("Duplicate candidate")
                        ids.add(c.candidate_id)
                    values.update(res.outputs)
                results[p.name] = (res.candidates if res else (), rep)
        return CollectionResult(
            MappingProxyType(
                {k: values[k] for k in (*exports, *required_outputs) if k in values}
            ),
            tuple(c for p in self.plan for c in results[p.name][0]),
            tuple(results[p.name][1] for p in self.plan),
        )
