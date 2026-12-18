import asyncio
import json
from collections.abc import Awaitable, Callable
from time import perf_counter
from typing import Protocol
from uuid import UUID, uuid4

from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from ai_read_harness.context.compressor.base import ExtractiveSummary
from ai_read_harness.context.compressor.strategies.extractive import extract_summary
from ai_read_harness.context.compressor.validator import summary_matches_prefix
from app.core.exceptions import DependencyUnavailable
from app.core.logging import get_logger
from app.modules.reading.contracts import History
from app.modules.reading.memory.policy import (
    POLICY_VERSION, REFRESH_TURNS, SCHEMA_VERSION, coverage, prefix_digest, summary_source,
)
from app.modules.reading.memory.repository import PostgresReadingMemoryRepository, ReadingMemoryRecord
from app.modules.reading.retrieval import IndexVersion

logger = get_logger(__name__)


class ReadingMemoryReader(Protocol):
    async def read_summary(
        self, history: History, *, book_id: str, index_version: IndexVersion,
    ) -> ExtractiveSummary | str | None: ...


def _validate(
    record: ReadingMemoryRecord, prefix: History, index_version: IndexVersion,
) -> tuple[ExtractiveSummary | None, str]:
    if (record.index_updated_at, record.index_job_id) != index_version:
        return None, "index_changed"
    if (record.schema_version, record.policy_version) != (SCHEMA_VERSION, POLICY_VERSION):
        return None, "version_changed"
    count = record.covered_turn_count
    if not 0 < count <= len(prefix):
        return None, "coverage_changed"
    covered = prefix[:count]
    if covered[-1].turn_id != record.covered_through_turn_id or prefix_digest(covered) != record.prefix_digest:
        return None, "prefix_changed"
    try:
        # JSONB returns arrays as lists. Validate in JSON mode so the strict
        # summary contract can decode its tuple of excerpts.
        summary = ExtractiveSummary.model_validate_json(json.dumps(record.summary, ensure_ascii=False))
    except ValidationError:
        return None, "invalid_summary"
    if summary.covered_turn_count != count or not summary_matches_prefix(summary, tuple(map(summary_source, covered))):
        return None, "invalid_summary"
    return summary, "hit"


class ReadingMemoryService:
    def __init__(
        self, repository: PostgresReadingMemoryRepository, session_id: UUID,
        read_committed: Callable[[], Awaitable[History]],
        *, refresh_on_read: bool = True,
    ) -> None:
        self._repository = repository
        self._session_id = session_id
        self._read_committed = read_committed
        self._refresh_on_read = refresh_on_read

    async def read_summary(
        self, history: History, *, book_id: str, index_version: IndexVersion,
    ) -> ExtractiveSummary | None:
        return await self._summary(coverage(history), book_id, index_version, refresh=self._refresh_on_read)

    async def reconcile_committed(self, *, book_id: str, index_version: IndexVersion) -> None:
        """Refresh against the latest committed history and the durable coverage watermark."""
        history = await self._read_committed()
        await self._summary(coverage(history), book_id, index_version, refresh=True)

    async def _summary(
        self, prefix: History, book_id: str, index_version: IndexVersion, *, refresh: bool,
    ) -> ExtractiveSummary | None:
        if not prefix:
            return None
        started = perf_counter()
        reason = "missing"
        outcome = "empty"
        covered = 0
        try:
            record = await self._repository.read(book_id, index_version)
            if record is not None:
                cached, reason = _validate(record, prefix, index_version)
                if cached is not None:
                    if not refresh or len(prefix) - cached.covered_turn_count < REFRESH_TURNS:
                        covered = cached.covered_turn_count
                        outcome = "hit"
                        return cached
                    reason = "coverage_advanced"
            if not refresh:
                return None
            summary = extract_summary(tuple(map(summary_source, prefix)))
            if summary is None:
                return None
            digest = prefix_digest(prefix)
            # The turn holds the reading session lock. Recheck the committed prefix
            # before publishing, including when a later caller repairs the history.
            try:
                current = coverage(await self._read_committed())
            except DependencyUnavailable:
                reason = "refresh_source_unavailable"
                return None
            if len(current) != len(prefix) or prefix_digest(current) != digest:
                reason = "refresh_source_changed"
                return None
            refreshed = await self._repository.replace(
                ReadingMemoryRecord(
                    session_id=self._session_id, book_id=book_id, index_updated_at=index_version[0],
                    index_job_id=index_version[1], revision=uuid4(), covered_turn_count=len(prefix),
                    covered_through_turn_id=prefix[-1].turn_id, prefix_digest=digest,
                    schema_version=SCHEMA_VERSION, policy_version=POLICY_VERSION,
                    summary=summary.model_dump(mode="json"),
                ),
                expected_revision=record.revision if record is not None else None,
            )
            if not refreshed:
                reason = "refresh_conflict_or_scope_changed"
                return None
            covered = summary.covered_turn_count
            outcome = "refreshed"
            return summary
        except (SQLAlchemyError, OSError):
            reason = "storage_unavailable"
            outcome = "unavailable"
            return None
        except asyncio.CancelledError:
            reason = "interrupted"
            outcome = "interrupted"
            raise
        finally:
            logger.info("reading_memory", outcome=outcome, reason=reason, covered_turns=covered,
                        elapsed_ms=(perf_counter() - started) * 1000)
