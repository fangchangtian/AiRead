"""Reservations are committed before transport, including retries and unknown outcomes."""

from app.shared.exceptions import ApplicationError
from ai_read_harness.exceptions import ModelError


class GuestLimit(ApplicationError):
    status_code = 429
    code = "GUEST_LIMIT"
    message = "体验额度已用完，请明天再试"


async def check_admission(conn, task):
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s,734120))", (task.user_id,)
    )
    row = await (
        await conn.execute(
            """
    SELECT count(*) FILTER(WHERE created_at >= date_trunc('day',now(),'UTC')),
    bool_or(submission_status IN ('pending','submitted') AND delivery_status='pending'
        AND ordering_key IS DISTINCT FROM %s)
    FROM ai_read_app.tasks WHERE user_id=%s AND task_type=%s""",
            (task.ordering_key, task.user_id, task.task_type),
        )
    ).fetchone()
    if task.task_type != "reading.ask" and row[0] > 20:
        raise GuestLimit()
    if task.task_type == "reading.ask" and row[1]:
        raise GuestLimit("请等待其他会话中的回答完成")


class DailyBudget:
    def __init__(self, pool, limit, reserve):
        if not 0 < reserve <= limit:
            raise ValueError("Invalid reserve")
        self.pool, self.limit, self.reserve = pool, limit, reserve

    async def available(self, conn=None):
        if conn is None:
            async with self.pool.connection() as db:
                return await self.available(db)
        row = await (
            await conn.execute("""
            SELECT reserved_fen FROM ai_read_app.model_budget
            WHERE day=(now() AT TIME ZONE 'Asia/Shanghai')::date
        """)
        ).fetchone()
        return row is None or row[0] + self.reserve <= self.limit

    async def check(self, conn):
        if not await self.available(conn):
            raise GuestLimit("今日全站问答额度已用完，北京时间零点恢复")

    async def __call__(self):
        async with self.pool.connection() as conn:
            cursor = await conn.execute(
                """
            INSERT INTO ai_read_app.model_budget AS b(day,reserved_fen)
            VALUES ((now() AT TIME ZONE 'Asia/Shanghai')::date,%s)
            ON CONFLICT(day) DO UPDATE SET reserved_fen=b.reserved_fen+excluded.reserved_fen,calls=b.calls+1
            WHERE b.reserved_fen+excluded.reserved_fen<=%s
            RETURNING calls""",
                (self.reserve, self.limit),
            )
            if not await cursor.fetchone():
                raise ModelError("Daily provider allowance exhausted")
