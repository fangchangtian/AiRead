"""Task admission uses PostgreSQL READ COMMITTED and a per-user unique key."""

from collections.abc import Awaitable, Callable, Mapping
from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from ai_read_harness.checkpoints import WorkflowIdentity
from ai_read_harness.contracts import canonical_json
from app.shared.ids import new_ulid
from app.tasks.models import DeliveryStatus, SubmissionStatus, Task, TaskRequest
from app.tasks.repository import TaskConflict


# Called under the App transaction. Only local writes, no commits or remote I/O.
BusinessWriter = Callable[[AsyncConnection, Task], Awaitable[None]]

# Only a definitive pre-publication answer rejection releases an ordered stream.
_BARRIER = """
    earlier.user_id=t.user_id AND earlier.ordering_key=t.ordering_key
    AND earlier.queue_position<t.queue_position
    AND earlier.delivery_status IN ('pending','blocked')
    AND NOT (earlier.task_type='reading.ask' AND earlier.delivery_status='blocked'
             AND earlier.error_code IS NOT DISTINCT FROM 'TASK_ANSWER_REJECTED')
"""


class PostgresTaskRepository:
    def __init__(
        self,
        pool: AsyncConnectionPool,
        *,
        writers: Mapping[str, BusinessWriter] | None = None,
        admissions: Mapping[str, BusinessWriter] | None = None,
    ):
        self._admissions = dict(admissions or {})
        self._writers = dict(writers or {})
        self._pool = pool

    async def accept(
        self,
        request: TaskRequest,
        *,
        workflow: WorkflowIdentity,
        ordering_key: str | None = None,
    ) -> Task:
        snapshot = TaskRequest.model_validate(request.model_dump())
        async with self._pool.connection() as conn:
            async with conn.transaction():
                await conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
                if ordering_key is not None:
                    # Allocate the position only after older admissions in this stream commit.
                    await conn.execute(
                        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                        (canonical_json([snapshot.user_id, ordering_key]),),
                    )
                cursor = await conn.execute(
                    """
                    INSERT INTO ai_read_app.tasks AS t
                        (task_id, run_id, user_id, task_type, idempotency_key,
                         input, input_digest, workflow_identity, ordering_key)
                    VALUES (%s,%s,%s,%s,%s,%s::json,%s,%s::json,%s)
                    ON CONFLICT (user_id, idempotency_key) DO NOTHING
                    RETURNING row_to_json(t)::text
                    """,
                    (
                        new_ulid(),
                        new_ulid(),
                        snapshot.user_id,
                        snapshot.task_type,
                        snapshot.idempotency_key,
                        canonical_json(snapshot.input),
                        snapshot.digest(),
                        workflow.model_dump_json(),
                        ordering_key,
                    ),
                )
                row = await cursor.fetchone()
                inserted = row is not None
                if row is None:
                    # The conflicting insert may only become visible in a new statement.
                    cursor = await conn.execute(
                        """SELECT row_to_json(t)::text FROM ai_read_app.tasks t
                           WHERE user_id = %s AND idempotency_key = %s""",
                        (snapshot.user_id, snapshot.idempotency_key),
                    )
                    row = await cursor.fetchone()
                    if row is None:
                        raise RuntimeError("Conflicting task disappeared")
                task = Task.model_validate_json(row[0])
                if not task.matches(snapshot):
                    raise TaskConflict()
                if inserted and task.user_id.startswith("guest_"):
                    from .quota import check_admission

                    await check_admission(conn, task)
                if inserted and (hook := self._admissions.get(task.task_type)):
                    await hook(conn, task)
        return task

    async def get(self, *, user_id: str, task_id: str) -> Task | None:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                """SELECT row_to_json(t)::text FROM ai_read_app.tasks t
                   WHERE user_id = %s AND task_id = %s""",
                (user_id, task_id),
            )
            row = await cursor.fetchone()
            return Task.model_validate_json(row[0]) if row else None

    async def pending(self, *, after: int, limit: int) -> list[tuple[int, str, str]]:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                f"""
                SELECT queue_position,user_id,task_id FROM ai_read_app.tasks t
                WHERE queue_position > %s AND submission_status IN ('pending','submitted')
                  AND delivery_status='pending'
                  AND (ordering_key IS NULL OR NOT EXISTS (
                     SELECT 1 FROM ai_read_app.tasks earlier
                     WHERE {_BARRIER}))
                ORDER BY queue_position LIMIT %s
            """,
                (after, limit),
            )
            return await cursor.fetchall()

    async def has_blocker(self, task: Task) -> bool:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                f"""SELECT 1 FROM ai_read_app.tasks t JOIN ai_read_app.tasks earlier
                    ON {_BARRIER} WHERE t.user_id=%s AND t.task_id=%s AND
                    (earlier.delivery_status='blocked' OR earlier.submission_status='blocked')
                    LIMIT 1""",
                (task.user_id, task.task_id),
            )
            return await cursor.fetchone() is not None

    async def recheck(self, task: Task) -> bool:
        if not task.can_recheck:
            return False
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                """UPDATE ai_read_app.tasks t SET delivery_status='pending',
                   error_code=NULL, updated_at=greatest(statement_timestamp(),updated_at)
                   WHERE t.task_id=%s AND t.user_id=%s AND t.updated_at=%s
                   AND t.run_id=%s AND t.submission_digest=%s
                   AND t.task_type='reading.ask' AND t.submission_status='submitted'
                   AND t.delivery_status='blocked' AND t.error_code='TASK_VERIFICATION_FAILED'
                   AND t.cancel_requested_at IS NULL AND t.ordering_key IS NOT NULL
                   AND NOT EXISTS (SELECT 1 FROM ai_read_app.reading_turns x WHERE x.task_id=t.task_id)
                   AND NOT EXISTS (SELECT 1 FROM ai_read_app.tasks later
                       WHERE later.user_id=t.user_id AND later.ordering_key=t.ordering_key
                       AND later.queue_position>t.queue_position AND later.submission_json IS NOT NULL)""",
                (
                    task.task_id,
                    task.user_id,
                    task.updated_at,
                    task.run_id,
                    task.submission_digest,
                ),
            )
            return cursor.rowcount == 1

    async def request_cancel(self, *, user_id: str, task_id: str) -> Task:
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                """
                UPDATE ai_read_app.tasks t SET
                    cancel_requested_at=greatest(statement_timestamp(),updated_at),
                    updated_at=greatest(statement_timestamp(),updated_at),
                    submission_status=CASE WHEN submission_json IS NULL AND submission_status='pending'
                        THEN 'cancelled' ELSE submission_status END,
                    delivery_status=CASE WHEN submission_json IS NULL AND submission_status='pending'
                        THEN 'skipped' ELSE delivery_status END
                WHERE user_id=%s AND task_id=%s AND cancel_requested_at IS NULL
                    AND submission_status IN ('pending','submitted') AND delivery_status='pending'
                RETURNING row_to_json(t)::text
            """,
                (user_id, task_id),
            )
            row = await cursor.fetchone()
            if row is None:
                cursor = await conn.execute(
                    "SELECT row_to_json(t)::text FROM ai_read_app.tasks t WHERE user_id=%s AND task_id=%s",
                    (user_id, task_id),
                )
                row = await cursor.fetchone()
                if row is None:
                    raise LookupError("Missing task")
            return Task.model_validate_json(row[0])

    async def advance(self, previous: Task, updated: Task) -> bool:
        async with self._pool.connection() as conn:
            async with conn.transaction():
                cursor = await conn.execute(
                    """
                    SELECT row_to_json(t)::text FROM ai_read_app.tasks t
                    WHERE user_id=%s AND task_id=%s FOR UPDATE
                    """,
                    (previous.user_id, previous.task_id),
                )
                row = await cursor.fetchone()
                if row is None or Task.model_validate_json(row[0]) != previous:
                    return False
                if previous.submission_status not in (
                    SubmissionStatus.PENDING,
                    SubmissionStatus.SUBMITTED,
                ):
                    return False
                if previous.delivery_status is not DeliveryStatus.PENDING:
                    return False
                if (
                    previous.submission_json is not None
                    and updated.submission_json != previous.submission_json
                ):
                    raise ValueError("Cannot replace a frozen submission")
                if updated.error_code != "TASK_HANDOFF_CORRUPT":
                    updated.submission()
                cursor = await conn.execute(
                    """
                    UPDATE ai_read_app.tasks t SET
                      submission_json=%s, submission_digest=%s,
                      submission_status=%s, delivery_status=%s,
                      result=%s::json, stopped=%s::json, error_code=%s,
                      delivered_at=CASE WHEN %s THEN greatest(statement_timestamp(),updated_at) END,
                      updated_at=greatest(statement_timestamp(),updated_at)
                    WHERE task_id=%s RETURNING row_to_json(t)::text
                    """,
                    (
                        updated.submission_json,
                        updated.submission_digest,
                        updated.submission_status.value,
                        updated.delivery_status.value,
                        canonical_json(updated.result)
                        if updated.result is not None
                        else None,
                        updated.stopped.model_dump_json() if updated.stopped else None,
                        updated.error_code,
                        updated.delivery_status is DeliveryStatus.DELIVERED,
                        previous.task_id,
                    ),
                )
                row = await cursor.fetchone()
                saved = Task.model_validate_json(row[0])
                writer = self._writers.get(saved.task_type)
                if (
                    writer is not None
                    and saved.delivery_status is DeliveryStatus.DELIVERED
                ):
                    await writer(conn, saved)
        return True
