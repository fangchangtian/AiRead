from datetime import datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger, DateTime, ForeignKey, String, UniqueConstraint, Uuid, and_, func, literal, or_, select, update,
)
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Mapped, mapped_column

from ai_read_harness.checkpoints.state import AgentState
from ai_read_harness.contracts import JSONObject
from ai_read_harness.run.exceptions import RunCancellationRequested as RunCancellationRequested
from ai_read_harness.run.exceptions import RunLeaseLost as RunLeaseLost
from ai_read_harness.run.lifecycle import validate_transition
from ai_read_harness.run.models import RunStatus
from app.core.exceptions import ApplicationError
from app.infra.database.models import Base, CreateAtMixin


class RunNotFound(ApplicationError):
    status_code = 404
    code = "RUN_NOT_FOUND"
    message = "运行不存在或无权访问"


class RunKeyConflict(ApplicationError):
    status_code = 409
    code = "RUN_IDEMPOTENCY_CONFLICT"
    message = "幂等键已用于不同的运行请求"


class CheckpointConflict(Exception):
    code = "RUN_CHECKPOINT_CONFLICT"


class AgentRun(CreateAtMixin, Base):
    __tablename__ = "agent_runs"
    __table_args__ = (UniqueConstraint("user_id", "idempotency_key", name="uq_agent_runs_idempotency"),)

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    user_id: Mapped[str] = mapped_column(String(64))
    idempotency_key: Mapped[str] = mapped_column(String(128))
    thread_id: Mapped[str] = mapped_column(String(128))
    workflow: Mapped[str] = mapped_column(String(64))
    input: Mapped[JSONObject] = mapped_column(JSONB)
    config_version: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16))
    attempt: Mapped[int] = mapped_column(default=0)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancel_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    checkpoint: Mapped[JSONObject] = mapped_column(JSONB)
    checkpoint_revision: Mapped[int] = mapped_column(default=0)
    event_sequence: Mapped[int] = mapped_column(BigInteger, default=0)
    result: Mapped[JSONObject | None] = mapped_column(JSONB(none_as_null=True))
    error_code: Mapped[str | None] = mapped_column(String(128))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AgentRunEvent(CreateAtMixin, Base):
    __tablename__ = "agent_run_events"

    run_id: Mapped[UUID] = mapped_column(ForeignKey(AgentRun.id, ondelete="CASCADE"), primary_key=True)
    sequence: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    type: Mapped[str] = mapped_column(String(32))
    data: Mapped[JSONObject] = mapped_column(JSONB)


class AgentRunOutbox(CreateAtMixin, Base):
    __tablename__ = "agent_run_outbox"
    __table_args__ = (UniqueConstraint("run_id", "generation", name="uq_agent_run_outbox_generation"),)

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    run_id: Mapped[UUID] = mapped_column(ForeignKey(AgentRun.id, ondelete="CASCADE"))
    generation: Mapped[int]
    publish_attempts: Mapped[int] = mapped_column(server_default="0")
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class RunRepository:
    def __init__(
        self, sessions: async_sessionmaker[AsyncSession], *, max_attempts: int | None = None,
        recovery_delay: timedelta = timedelta(0), dispatch_enabled: bool = False,
    ) -> None:
        self._sessions = sessions
        self._max_attempts = max_attempts
        self._recovery_delay = recovery_delay
        self._dispatch_enabled = dispatch_enabled

    async def create(
        self, user_id: str, key: str, thread_id: str, workflow: str,
        payload: JSONObject, config_version: str,
    ) -> tuple[AgentRun, bool]:
        async with self._sessions.begin() as db:
            run = await db.scalar(
                insert(AgentRun).values(
                    id=uuid4(), user_id=user_id, idempotency_key=key, thread_id=thread_id,
                    workflow=workflow, input=payload, config_version=config_version,
                    status=RunStatus.QUEUED, checkpoint=AgentState().model_dump(mode="json"),
                ).on_conflict_do_nothing(constraint="uq_agent_runs_idempotency").returning(AgentRun)
            )
            if run is not None:
                self._event(db, run, "queued")
                if self._dispatch_enabled:
                    db.add(AgentRunOutbox(id=uuid4(), run_id=run.id, generation=0))
                return run, True
            existing = (await db.scalars(select(AgentRun).where(
                AgentRun.user_id == user_id, AgentRun.idempotency_key == key,
            ))).one()
            if (existing.thread_id, existing.workflow, existing.input) != (thread_id, workflow, payload):
                raise RunKeyConflict()
            return existing, False

    async def get(self, user_id: str, run_id: UUID) -> AgentRun:
        async with self._sessions() as db:
            return await self._owned(db, user_id, run_id)

    async def events(self, user_id: str, run_id: UUID, *, after: int, limit: int) -> list[AgentRunEvent]:
        _, events = await self.event_window(user_id, run_id, after=after, limit=limit)
        return events

    async def event_window(
        self, user_id: str, run_id: UUID, *, after: int, limit: int,
    ) -> tuple[AgentRun, list[AgentRunEvent]]:
        async with self._sessions() as db:
            run = await self._owned(db, user_id, run_id)
            if after >= run.event_sequence:
                return run, []
            # Bound the page to the events committed with the observed Run state.
            events = await db.scalars(select(AgentRunEvent).where(
                AgentRunEvent.run_id == run_id, AgentRunEvent.sequence > after,
                AgentRunEvent.sequence <= run.event_sequence,
            ).order_by(AgentRunEvent.sequence).limit(limit))
            return run, list(events)

    async def cancel(self, user_id: str, run_id: UUID) -> AgentRun:
        async with self._sessions.begin() as db:
            run = await self._owned(db, user_id, run_id, lock=True)
            status = RunStatus(run.status)
            if status.terminal:
                return run
            now = await self._now(db)
            if run.cancel_requested_at is None:
                run.cancel_requested_at = now
                self._event(db, run, "cancel_requested")
            if status is RunStatus.QUEUED or (run.lease_until is not None and run.lease_until <= now):
                self._finish(db, run, RunStatus.CANCELLED, now)
            return run

    def _eligible(self, workflow: str):
        expired = AgentRun.lease_until <= func.now()
        if self._recovery_delay:
            delay = literal(self._recovery_delay).op("*")(AgentRun.attempt)
            expired = and_(expired, AgentRun.lease_until + delay <= func.now())
        return and_(AgentRun.workflow == workflow, or_(
            AgentRun.status == RunStatus.QUEUED,
            and_(AgentRun.status == RunStatus.RUNNING, expired),
        ))

    @staticmethod
    def _current_dispatch():
        return and_(AgentRunOutbox.run_id == AgentRun.id, AgentRunOutbox.generation == AgentRun.attempt)

    async def schedule_dispatches(self, workflow: str, *, repair_after: timedelta, limit: int = 100) -> int:
        """Queue orphaned/backfilled Runs and retry notifications that did not lead to a claim."""
        async with self._sessions.begin() as db:
            rows = (await db.execute(
                select(AgentRun.id, AgentRun.attempt).outerjoin(AgentRunOutbox, self._current_dispatch()).where(
                    self._eligible(workflow),
                    or_(AgentRunOutbox.id.is_(None), AgentRunOutbox.published_at <= func.now() - repair_after),
                ).order_by(AgentRun.created_at, AgentRun.id).limit(limit).with_for_update(of=AgentRun, skip_locked=True)
            )).all()
            if rows:
                await db.execute(insert(AgentRunOutbox).values([
                    {"id": uuid4(), "run_id": run_id, "generation": attempt} for run_id, attempt in rows
                ]).on_conflict_do_update(
                    constraint="uq_agent_run_outbox_generation",
                    set_={"published_at": None, "available_at": func.now()},
                    where=AgentRunOutbox.published_at <= func.now() - repair_after,
                ))
            return len(rows)

    async def claim(
        self, workflow: str, config_version: str, lease: timedelta, *,
        dispatch: tuple[UUID, UUID] | None = None,
    ) -> AgentRun | None:
        async with self._sessions.begin() as db:
            statement = select(AgentRun).where(self._eligible(workflow))
            if dispatch is not None:
                dispatch_id, run_id = dispatch
                statement = statement.join(AgentRunOutbox, self._current_dispatch()).where(
                    AgentRun.id == run_id, AgentRunOutbox.id == dispatch_id,
                )
            run = await db.scalar(statement.order_by(AgentRun.created_at, AgentRun.id).limit(1)
                                  .with_for_update(of=AgentRun, skip_locked=True))
            if run is None:
                return None
            now = await self._now(db)
            if run.cancel_requested_at is not None:
                self._finish(db, run, RunStatus.CANCELLED, now)
                return None
            if self._max_attempts is not None and run.attempt >= self._max_attempts:
                self._finish(db, run, RunStatus.FAILED, now, error_code="RUN_ATTEMPTS_EXHAUSTED")
                return None
            if run.status == RunStatus.QUEUED:
                validate_transition(RunStatus(run.status), RunStatus.RUNNING)
                run.status = RunStatus.RUNNING
                run.started_at = now
                event_type = "running"
            else:
                event_type = "resumed"
            if run.config_version != config_version:
                # Keep the lifecycle and its events consistent even for a queued run.
                if event_type == "running":
                    self._event(db, run, event_type)
                self._finish(db, run, RunStatus.FAILED, now, error_code="RUN_CONFIG_CHANGED")
                return None
            run.attempt += 1
            run.lease_until = now + lease
            self._event(db, run, event_type)
            return run

    async def cancellation_pending(self, run_id: UUID, attempt: int) -> bool:
        async with self._sessions() as db:
            run = await self._claimed(db, run_id, attempt, lock=False)
            return run.cancel_requested_at is not None

    async def renew_lease(self, run_id: UUID, attempt: int, lease: timedelta) -> bool:
        """Extend a valid lease. Return true when the current attempt was cancelled."""
        async with self._sessions.begin() as db:
            renewed = await db.scalar(update(AgentRun).where(
                AgentRun.id == run_id,
                AgentRun.attempt == attempt,
                AgentRun.status == RunStatus.RUNNING,
                AgentRun.lease_until > func.clock_timestamp(),
                AgentRun.cancel_requested_at.is_(None),
            ).values(lease_until=func.clock_timestamp() + lease).returning(AgentRun.id))
            if renewed is not None:
                return False
            run = await self._claimed(db, run_id, attempt)
            return run.cancel_requested_at is not None

    async def save_checkpoint(
        self, run_id: UUID, attempt: int, revision: int, state: AgentState,
    ) -> int:
        async with self._sessions.begin() as db:
            run = await self._claimed(db, run_id, attempt)
            if run.cancel_requested_at is not None:
                raise RunCancellationRequested()
            if run.checkpoint_revision != revision:
                raise CheckpointConflict()
            run.checkpoint = state.model_dump(mode="json")
            run.checkpoint_revision += 1
            self._event(db, run, "checkpoint_saved", step=state.step, revision=run.checkpoint_revision)
            return run.checkpoint_revision

    async def append_answer_event(self, run_id: UUID, attempt: int, kind: str, data: JSONObject) -> None:
        if kind not in {"answer_delta", "answer_end"}:
            raise ValueError("Unexpected answer event")
        async with self._sessions.begin() as db:
            run = await self._claimed(db, run_id, attempt)
            if run.cancel_requested_at is not None:
                raise RunCancellationRequested()
            self._event(db, run, kind, **data)

    async def finish(
        self, run_id: UUID, attempt: int, status: RunStatus,
        *, result: JSONObject | None = None, error_code: str | None = None,
    ) -> None:
        async with self._sessions.begin() as db:
            run = await self._claimed(db, run_id, attempt)
            now = await self._now(db)
            if run.cancel_requested_at is not None:
                self._finish(db, run, RunStatus.CANCELLED, now)
                return
            self._finish(db, run, status, now, result=result, error_code=error_code)

    @staticmethod
    async def _now(db: AsyncSession) -> datetime:
        return (await db.execute(select(func.clock_timestamp()))).scalar_one()

    @staticmethod
    async def _owned(db: AsyncSession, user_id: str, run_id: UUID, *, lock: bool = False) -> AgentRun:
        statement = select(AgentRun).where(AgentRun.id == run_id, AgentRun.user_id == user_id)
        run = await db.scalar(statement.with_for_update() if lock else statement)
        if run is None:
            raise RunNotFound()
        return run

    async def _claimed(self, db: AsyncSession, run_id: UUID, attempt: int, *, lock: bool = True) -> AgentRun:
        run = await db.get(AgentRun, run_id, with_for_update=lock)
        if (
            run is None or run.status != RunStatus.RUNNING or run.attempt != attempt
            or run.lease_until is None or run.lease_until <= await self._now(db)
        ):
            raise RunLeaseLost()
        return run

    @staticmethod
    def _event(db: AsyncSession, run: AgentRun, event_type: str, **data) -> None:
        run.event_sequence += 1
        db.add(AgentRunEvent(
            run_id=run.id, sequence=run.event_sequence, type=event_type,
            data={"attempt": run.attempt, **data},
        ))

    def _finish(
        self, db: AsyncSession, run: AgentRun, status: RunStatus, now: datetime,
        *, result: JSONObject | None = None, error_code: str | None = None,
    ) -> None:
        validate_transition(RunStatus(run.status), status)
        run.status = status
        run.finished_at = now
        run.lease_until = None
        run.result = result
        run.error_code = error_code
        self._event(db, run, status.value, **({"error_code": error_code} if error_code else {}))
