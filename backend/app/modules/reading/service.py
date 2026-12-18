import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from functools import partial
from time import perf_counter
from uuid import UUID, uuid4

from langgraph.checkpoint.base import BaseCheckpointSaver
from sqlalchemy import text
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from ai_read_harness.rag.types import RankedEvidence, RetrievedChunk
from ai_read_harness.run.context import RunContext
from ai_read_harness.run.exceptions import RunCancellationRequested, RunLeaseLost
from ai_read_harness.runtime.runner import RunRunner
from ai_read_harness.threads import thread_key
from app.core.exceptions import ApplicationError, Unauthorized
from app.core.logging import get_logger
from app.infra.observability.langfuse import reading_observation, update_observation
from app.modules.books.exceptions import BookNotReady
from app.modules.books.ports import IngestQueue, ObjectStorage
from app.modules.books.repository import BookRepository
from app.modules.books.schemas import document_revision
from app.modules.books.service import BookService
from app.modules.reading.citations import ResolvedCitation, resolve_citation
from app.modules.reading.context.providers import ReadingScope, reading_scope
from app.modules.reading.memory.policy import RECENT_TURNS
from app.modules.reading.memory.repository import PostgresReadingMemoryRepository
from app.modules.reading.memory.service import ReadingMemoryService
from app.modules.reading.position import ReadingAnchor, ReadingPosition
from app.modules.reading.repository import ReadingSession, ReadingSessionRepository
from app.modules.reading.state import CompletedTurn, ReadingCheckpoints, ReadingSnapshot, ReadingStateUnavailable
from app.modules.reading.retrieval import HybridSearchResult, IndexVersion
from app.modules.reading.contracts import FinalizeAnswer, Generate, ReadingTurnTimeout, Retrieve, Rewrite, SupplementEvidence
from app.modules.reading.workflows.grounded_qa import answer_question

logger = get_logger(__name__)
class ReadingSessionNotFound(ApplicationError):
    status_code = 404
    code = "READING_SESSION_NOT_FOUND"
    message = "阅读会话不存在或无权访问"


class ReadingSessionBusy(ApplicationError):
    status_code = 409
    code = "READING_SESSION_BUSY"
    message = "会话正在处理另一轮，请重试"


class ReadingTurnConflict(ApplicationError):
    status_code = 409
    code = "READING_TURN_CONFLICT"
    message = "轮次 ID 已用于不同的提问内容"


class ReadingForkTurnNotFound(ApplicationError):
    status_code = 404
    code = "READING_FORK_TURN_NOT_FOUND"
    message = "找不到可用于分叉的已完成轮次"


class ReadingBranchConflict(ApplicationError):
    status_code = 409
    code = "READING_BRANCH_CONFLICT"
    message = "此分支请求标识已用于另一轮次"


@dataclass(frozen=True)
class ReadingTurn:
    completed: CompletedTurn
    citations: tuple[ResolvedCitation, ...]


class ReadingService:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        lock_engine: AsyncEngine,
        checkpoints: ReadingCheckpoints,
        *,
        storage: ObjectStorage,
        queue: IngestQueue,
        retrieve: Retrieve,
        timeout_seconds: float = 45,
        runner: RunRunner | None = None,
        config_version: str = "default",
        memory_maintenance_enabled: bool = False,
    ) -> None:
        self._sessions = sessions
        self._lock_engine = lock_engine
        self._checkpoints = checkpoints
        self._storage = storage
        self._queue = queue
        self._retrieve = retrieve
        self._timeout_seconds = timeout_seconds
        self._runner = runner or RunRunner()
        self._config_version = config_version
        self._memory_maintenance_enabled = memory_maintenance_enabled

    def _books(self, db: AsyncSession) -> BookService:
        return BookService(db, storage=self._storage, queue=self._queue)

    @staticmethod
    def _user(user_id: str) -> str:
        user_id = user_id.strip()
        if not user_id:
            raise Unauthorized()
        return user_id

    async def create_session(self, user_id: str, book_id: str) -> ReadingSession:
        user_id = self._user(user_id)
        async with self._sessions() as db, db.begin():
            book = await self._books(db).require_ready(user_id, book_id)
            return await ReadingSessionRepository(db).add(uuid4(), user_id, book.id)

    async def create_branch(
        self, user_id: str, session_id: UUID, turn_id: UUID, key: str,
    ) -> tuple[ReadingSession, bool]:
        user_id = self._user(user_id)
        async with self._sessions() as db, db.begin():
            repository = ReadingSessionRepository(db)
            parent = await repository.get_owned(session_id, user_id)
            if parent is None:
                raise ReadingSessionNotFound()
            await self._books(db).get_book(user_id, parent.book_id)

            existing = await repository.get_branch_request(parent, key)
            if existing is None:
                shared = await self._shared_snapshots(parent, repository)
                local = await self._checkpoints.load(parent.id)
                source = next((snapshot for snapshot in (*shared, local)
                               if any(turn.turn_id == turn_id for turn in snapshot.turns)), None)
                if source is None or source.checkpoint_id is None:
                    raise ReadingForkTurnNotFound()
                branch = await repository.add_branch(
                    uuid4(), parent, source.session_id, turn_id, source.checkpoint_id, key,
                )
                if branch is not None:
                    return branch, True
                existing = await repository.get_branch_request(parent, key)
                if existing is None:
                    raise ReadingStateUnavailable()
            if existing.fork_turn_id != turn_id:
                raise ReadingBranchConflict()
            return existing, False

    async def _shared_snapshots(
        self, session: ReadingSession, repository: ReadingSessionRepository,
    ) -> tuple[ReadingSnapshot, ...]:
        snapshots: list[ReadingSnapshot] = []
        seen = {session.id}
        while session.fork_source_session_id is not None:
            source_id = session.fork_source_session_id
            checkpoint_id = session.fork_checkpoint_id
            if source_id in seen or not checkpoint_id:
                raise ReadingStateUnavailable()
            source = await repository.get_owned(source_id, session.user_id)
            if source is None or source.book_id != session.book_id:
                raise ReadingStateUnavailable()
            snapshot = await self._checkpoints.load(source.id, checkpoint_id)
            for index, turn in enumerate(snapshot.turns):
                if turn.turn_id == session.fork_turn_id:
                    snapshots.append(replace(snapshot, turns=snapshot.turns[:index + 1]))
                    break
            else:
                raise ReadingStateUnavailable()
            seen.add(source_id)
            session = source
        return tuple(reversed(snapshots))

    async def _inherited_history(self, session: ReadingSession) -> tuple[CompletedTurn, ...]:
        if session.fork_source_session_id is None:
            return ()
        async with self._sessions() as db:
            snapshots = await self._shared_snapshots(session, ReadingSessionRepository(db))
        return tuple(turn for snapshot in snapshots for turn in snapshot.turns)

    async def _visible_history(self, session: ReadingSession) -> tuple[CompletedTurn, ...]:
        inherited = await self._inherited_history(session)
        local = await self._checkpoints.read(session.id)
        return (*inherited, *local)

    async def list_sessions(
        self, user_id: str, book_id: str, *, offset: int, limit: int, archived: bool = False,
    ) -> list[ReadingSession]:
        user_id = self._user(user_id)
        async with self._sessions() as db:
            book = await self._books(db).get_book(user_id, book_id)
            return await ReadingSessionRepository(db).list_owned(
                user_id, book.id, offset=offset, limit=limit, archived=archived,
            )

    async def update_session(
        self, user_id: str, session_id: UUID, *, title: str | None, archived: bool | None,
    ) -> ReadingSession:
        user_id = self._user(user_id)
        async with self._sessions() as db, db.begin():
            reading = await ReadingSessionRepository(db).update_owned(
                session_id, user_id, title=title, archived=archived,
            )
            if reading is None:
                raise ReadingSessionNotFound()
            await self._books(db).get_book(user_id, reading.book_id)
            return reading

    async def get_session(self, user_id: str, session_id: UUID) -> ReadingSession:
        user_id = self._user(user_id)
        async with self._sessions() as db:
            reading = await ReadingSessionRepository(db).get_owned(session_id, user_id)
            if reading is None:
                raise ReadingSessionNotFound()
            await self._books(db).get_book(user_id, reading.book_id)
            return reading

    async def _authorized_book(self, user_id: str, session_id: UUID) -> str:
        return (await self.get_session(user_id, session_id)).book_id

    async def authorize_session(self, user_id: str, session_id: UUID) -> None:
        await self._authorized_book(self._user(user_id), session_id)

    async def load_skill_config(self, user_id: str, session_id: UUID) -> dict | None:
        async with self._sessions() as db:
            reading = await ReadingSessionRepository(db).get_owned(session_id, self._user(user_id))
            if reading is None:
                raise ReadingSessionNotFound()
            book = await self._books(db).get_book(user_id, reading.book_id)
            return book.skill_config

    def bind_memory(self, user_id: str, session_id: UUID) -> ReadingMemoryService:
        async def read_history() -> tuple[CompletedTurn, ...]:
            return await self._visible_history(await self.get_session(user_id, session_id))

        return ReadingMemoryService(
            PostgresReadingMemoryRepository(self._sessions, self._user(user_id), session_id),
            session_id, read_history,
            refresh_on_read=not self._memory_maintenance_enabled,
        )

    async def _maintain_memory(
        self, user_id: str, session_id: UUID, book_id: str, version: IndexVersion | None,
        *, turn_count: int, deadline: float | None,
    ) -> None:
        if not self._memory_maintenance_enabled or version is None or turn_count <= RECENT_TURNS:
            return
        timeout = 0.5
        if deadline is not None:
            # Leave part of the request's remaining time for completing the Run or API response.
            timeout = min(timeout, (deadline - asyncio.get_running_loop().time()) / 2)
        if timeout <= 0:
            return
        try:
            async with asyncio.timeout(timeout):
                await self.bind_memory(user_id, session_id).reconcile_committed(book_id=book_id, index_version=version)
        except (RunCancellationRequested, RunLeaseLost):
            raise
        except Exception as error:
            logger.warning("reading_memory_reconcile_failed", session_id=str(session_id),
                           error_type=type(error).__name__)

    async def _version(self, user_id: str, book_id: str, *, ready: bool) -> IndexVersion | None:
        async with self._sessions() as db:
            books = self._books(db)
            if ready:
                await books.require_ready(user_id, book_id)
            else:
                await books.get_book(user_id, book_id)
            version = await BookRepository(db).get_ready_index_version(book_id, user_id)
            if ready and version is None:
                raise BookNotReady()
            return version

    @staticmethod
    def _turn_view(turn: CompletedTurn, version: IndexVersion | None) -> ReadingTurn:
        return ReadingTurn(turn, tuple(
            resolve_citation(citation, version) for citation in turn.citation_check.citations
        ))

    async def note_source(self, user_id: str, book_id: str, session_id: UUID, turn_id: UUID):
        session = await self.get_session(user_id, session_id)
        if session.book_id != book_id:
            raise ReadingSessionNotFound()
        async with self._sessions() as db:
            shared = await self._shared_snapshots(session, ReadingSessionRepository(db))
        for snapshot in (*shared, await self._checkpoints.load(session.id)):
            for turn in snapshot.turns:
                if turn.turn_id == turn_id:
                    return snapshot.session_id, turn
        raise ReadingForkTurnNotFound()

    async def note_version(self, user_id: str, book_id: str):
        return await self._version(self._user(user_id), book_id, ready=False)

    async def read_history(self, user_id: str, session_id: UUID) -> tuple[ReadingTurn, ...]:
        user_id = self._user(user_id)
        session = await self.get_session(user_id, session_id)
        history = await self._visible_history(session)
        version = await self._version(user_id, session.book_id, ready=False)
        return tuple(self._turn_view(turn, version) for turn in history)

    async def _read_position(
        self, user_id: str, book_id: str, version: IndexVersion, anchor: ReadingAnchor | None,
    ) -> tuple[ReadingPosition | None, HybridSearchResult | None]:
        if anchor is None or anchor.book_id != book_id:
            return None, None
        revision = document_revision(version)
        if anchor.document_revision != revision:
            return None, None
        async with self._sessions() as db:
            page = await self._books(db).read_document(user_id, book_id, start=anchor.ord, limit=2)
        if page.document_revision != revision:
            raise BookNotReady("书籍索引已变更，请重新检索")
        if not page.chunks or page.chunks[0].ord != anchor.ord:
            return None, None
        selected = page.chunks[0]
        following = page.chunks[1] if len(page.chunks) > 1 else None
        if following is not None and following.char_end <= selected.char_end:
            following = None
        chunks = (selected,) if following is None else (selected, following)
        hits = tuple(RankedEvidence(
            RetrievedChunk(book_id=book_id, score=0, **chunk.model_dump()),
            vector_rank=None, keyword_rank=None, fusion_score=0,
        ) for chunk in chunks)
        position = ReadingPosition(
            selected.ord, following.ord if following is not None else None,
            max(0, selected.char_end - following.char_start) if following is not None else 0,
        )
        return position, HybridSearchResult(book_id, version, hits, (), "disabled", None)

    async def run_turn(
        self,
        user_id: str,
        session_id: UUID,
        turn_id: UUID,
        question: str,
        *,
        generate: Generate,
        rewrite: Rewrite | None = None,
        managed_run: bool = False,
        run_context: RunContext | None = None,
        ensure_active: Callable[[], Awaitable[None]] | None = None,
        reading_anchor: ReadingAnchor | None = None,
        supplement: SupplementEvidence | None = None,
        graph_saver: BaseCheckpointSaver | None = None,
        finalize: FinalizeAnswer | None = None,
    ) -> ReadingTurn:
        user_id = self._user(user_id)
        if not question.strip():
            raise ValueError("question must not be empty")
        started = perf_counter()
        try:
            async with asyncio.timeout(self._timeout_seconds) as budget:
                session = await self.get_session(user_id, session_id)
                async with self._lock_engine.begin() as lock:
                    acquired = await lock.scalar(
                        text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))"),
                        {"key": f"reading-session:{session_id}"},
                    )
                    if not acquired:
                        raise ReadingSessionBusy()
                    result = await self._run_locked(
                        session, turn_id, question, generate, rewrite, budget.when(),
                        managed_run=managed_run, run_context=run_context, ensure_active=ensure_active,
                        reading_anchor=reading_anchor,
                        supplement=supplement, graph_saver=graph_saver, finalize=finalize,
                    )
        except PoolTimeout as error:
            logger.warning("reading_turn_timeout", error_code="READING_POOL_TIMEOUT",
                           elapsed_ms=(perf_counter() - started) * 1000)
            raise ReadingTurnTimeout() from error
        except TimeoutError as error:
            logger.warning("reading_turn_timeout", error_code="READING_TURN_TIMEOUT",
                           elapsed_ms=(perf_counter() - started) * 1000)
            raise ReadingTurnTimeout() from error
        except (ReadingSessionBusy, ReadingTurnConflict, BookNotReady) as exc:
            logger.info("reading_turn_conflict", reason=exc.code)
            raise
        logger.info(
            "reading_turn_completed", citations=len(result.citations),
            elapsed_ms=(perf_counter() - started) * 1000,
        )
        return result

    async def _run_locked(
        self, session: ReadingSession, turn_id: UUID,
        question: str, generate: Generate, rewrite: Rewrite | None, deadline: float | None,
        *, managed_run: bool = False, run_context: RunContext | None = None,
        ensure_active: Callable[[], Awaitable[None]] | None = None,
        reading_anchor: ReadingAnchor | None = None,
        supplement: SupplementEvidence | None = None,
        graph_saver: BaseCheckpointSaver | None = None,
        finalize: FinalizeAnswer | None = None,
    ) -> ReadingTurn:
        started = perf_counter()
        user_id, session_id, book_id = session.user_id, session.id, session.book_id
        inherited = await self._inherited_history(session)
        local = await self._checkpoints.read(session_id)
        history = (*inherited, *local)
        deadlines = (deadline, run_context.deadline if run_context else None)
        effective_deadline = min((value for value in deadlines if value is not None), default=None)
        logger.info("reading_history_loaded", turn_id=str(turn_id), turns=len(history),
                    elapsed_ms=(perf_counter() - started) * 1000)
        if any(turn.turn_id == turn_id for turn in inherited):
            raise ReadingTurnConflict("继承的轮次 ID 不能用于新提问")
        for turn in local:
            if turn.turn_id == turn_id:
                version = await self._version(user_id, book_id, ready=False)
                if turn.question != question or turn.reading_anchor != reading_anchor:
                    raise ReadingTurnConflict()
                await self._maintain_memory(
                    user_id, session_id, book_id, version, turn_count=len(history), deadline=effective_deadline,
                )
                return self._turn_view(turn, version)

        version = await self._version(user_id, book_id, ready=True)
        if version is None:
            raise BookNotReady()
        context = run_context or RunContext(
            thread_key("reading", session_id), uuid4().hex, deadline, self._config_version,
        )
        async def execute() -> ReadingTurn:
            if reading_anchor is not None and ensure_active is not None:
                await ensure_active()
            position, positioned_result = await self._read_position(user_id, book_id, version, reading_anchor)
            token = reading_scope.set(ReadingScope(
                user_id, session_id, turn_id, book_id, version, context.config_version,
                effective_deadline, context.run_id, ensure_active,
                position=position, requested_anchor=reading_anchor is not None,
            ))
            try:
                turn = await answer_question(
                    question, history, turn_id=turn_id, book_id=book_id,
                    expected_version=version, retrieve=partial(self._retrieve, user_id, book_id),
                    generate=generate, rewrite=rewrite, positioned_result=positioned_result,
                    supplement=supplement, graph_saver=graph_saver, finalize=finalize,
                )
            finally:
                reading_scope.reset(token)
            if await self._version(user_id, book_id, ready=True) != version:
                raise BookNotReady("书籍索引已变更，请重新检索")
            if ensure_active is not None:
                await ensure_active()
            if reading_anchor is not None:
                turn = turn.model_copy(update={"reading_anchor": reading_anchor})
            with reading_observation("reading.checkpoint") as observation:
                await self._checkpoints.save(session_id, (*local, turn))
                update_observation(observation, metadata={"outcome": "committed"})
            logger.info("reading_turn_committed", stage="checkpoint_write", outcome="committed")
            current_version = await self._version(user_id, book_id, ready=False)
            await self._maintain_memory(
                user_id, session_id, book_id, current_version,
                turn_count=len(history) + 1, deadline=effective_deadline,
            )
            return self._turn_view(turn, current_version)

        if managed_run:
            return await execute()
        return await self._runner.run(context, execute)

    async def ensure_current_turn_book(self) -> None:
        scope = reading_scope.get()
        if scope is None:
            raise RuntimeError("Reading requires an active authorized turn")
        if await self._version(scope.user_id, scope.book_id, ready=True) != scope.index_version:
            raise BookNotReady("书籍索引已变更，请重新检索")

    async def retrieve_for_turn(self, query: str) -> HybridSearchResult:
        scope = reading_scope.get()
        if scope is None:
            raise RuntimeError("Reading retrieval requires an active authorized turn")
        return await self._retrieve(scope.user_id, scope.book_id, query)
