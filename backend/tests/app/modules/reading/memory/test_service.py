from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from sqlalchemy.exc import OperationalError

from app.modules.reading.citations import CitationCheck
from app.modules.reading.memory.policy import POLICY_VERSION, REFRESH_TURNS, coverage, prefix_digest
from app.modules.reading.memory.service import ReadingMemoryService
from app.modules.reading.state import CompletedTurn


def _history(size):
    return tuple(
        CompletedTurn(turn_id=uuid4(), question=f"第 {i} 个概念是什么意思？", answer="解释",
                      citation_check=CitationCheck(citations=(), unknown_numbers=()), evidence_count=0)
        for i in range(size)
    )


async def test_reuse_and_replace_on_same_length_change_or_policy_upgrade():
    session_id = uuid4()
    history = _history(5 + REFRESH_TURNS)
    version = (datetime.now(timezone.utc), None)
    repository = SimpleNamespace(read=AsyncMock(return_value=None), replace=AsyncMock(return_value=True))
    committed = AsyncMock()
    service = ReadingMemoryService(repository, session_id, committed)

    async def read(turns):
        committed.return_value = turns
        return await service.read_summary(turns, book_id="book", index_version=version)

    first = await read(history[:5])
    original = repository.replace.await_args.args[0]
    assert first.covered_turn_count == 2
    assert all(item.turn_id in {str(turn.turn_id) for turn in history[:2]} for item in first.excerpts)
    assert original.prefix_digest == prefix_digest(coverage(history[:5]))
    repository.read.return_value = original
    assert await read(history[:6]) == first
    assert repository.replace.await_count == 1

    edited = (history[0].model_copy(update={"answer": "同轮次的修复结果"}), *history[1:5])
    assert await read(edited) == first
    replacement = repository.replace.await_args.args[0]
    assert replacement.prefix_digest != original.prefix_digest
    assert repository.replace.await_args.kwargs["expected_revision"] == original.revision

    replacement.policy_version = "old-policy"
    repository.read.return_value = replacement
    assert await read(edited) == first
    assert repository.replace.await_args.args[0].policy_version == POLICY_VERSION

    repository.read.return_value = original
    expanded = await read(history)
    assert expanded.covered_turn_count == first.covered_turn_count + REFRESH_TURNS


async def test_refresh_does_not_publish_a_changed_source_and_storage_failure_degrades():
    history = _history(5)
    repository = SimpleNamespace(read=AsyncMock(return_value=None), replace=AsyncMock())
    service = ReadingMemoryService(repository, uuid4(), AsyncMock(return_value=history[:-1]))
    version = (datetime.now(timezone.utc), None)
    assert await service.read_summary(history, book_id="book", index_version=version) is None
    repository.replace.assert_not_awaited()
    repository.read.side_effect = OperationalError("select", {}, RuntimeError("offline"))
    assert await service.read_summary(history, book_id="book", index_version=version) is None
    repository.replace.assert_not_awaited()


async def test_read_only_memory_repairs_committed_gaps_and_reuses_valid_old_summary():
    history = _history(5 + REFRESH_TURNS)
    version = (datetime.now(timezone.utc), "index")
    repository = SimpleNamespace(read=AsyncMock(return_value=None), replace=AsyncMock(return_value=True))
    committed = AsyncMock(return_value=history[:5])
    service = ReadingMemoryService(repository, uuid4(), committed, refresh_on_read=False)
    scope = {"book_id": "book", "index_version": version}

    assert await service.read_summary(history[:5], **scope) is None
    repository.replace.assert_not_awaited()
    committed.assert_not_awaited()
    await service.reconcile_committed(**scope)
    first = repository.replace.await_args.args[0]
    assert first.covered_turn_count == 2

    committed.return_value = history
    repository.read.return_value = first
    cached = await service.read_summary(history, **scope)
    assert cached.covered_turn_count == 2
    repository.replace.assert_awaited_once()
    await service.reconcile_committed(**scope)
    latest = repository.replace.await_args.args[0]
    assert latest.covered_turn_count == 2 + REFRESH_TURNS
    assert repository.replace.await_args.kwargs["expected_revision"] == first.revision
    repository.read.return_value = latest
    await service.reconcile_committed(**scope)
    assert repository.replace.await_count == 2

    edited = history[0].model_copy(update={"answer": "已更正的轮次"}), *history[1:]
    assert await service.read_summary(edited, **scope) is None
    assert repository.replace.await_count == 2
    committed.return_value = edited
    await service.reconcile_committed(**scope)
    assert repository.replace.await_args.args[0].prefix_digest == prefix_digest(coverage(edited))
