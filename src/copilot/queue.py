"""Procrastinate job queue, in the same Postgres database as everything else.

`defer_in_transaction` enqueues a job on the caller's connection, so the ticket change,
its audit event and its next job commit or roll back together.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import procrastinate
from psycopg import AsyncConnection, errors
from psycopg.types.json import Jsonb

from copilot.config import get_settings

app = procrastinate.App(
    connector=procrastinate.PsycopgConnector(conninfo=get_settings().database_url),
    import_paths=["copilot.worker.tasks"],
)


async def defer_in_transaction(
    conn: AsyncConnection,
    task_name: str,
    args: dict[str, Any],
    *,
    queue: str,
    lock: str | None = None,
    queueing_lock: str | None = None,
    scheduled_at: datetime | None = None,
    priority: int = 0,
) -> int | None:
    """Enqueue a job inside the caller's transaction.

    Returns the job id, or None when `queueing_lock` is held by a job that is already
    waiting: that job will pick up the new state, so a second one is not needed.
    """
    try:
        async with conn.transaction():  # savepoint: a lock conflict must not abort the caller
            cur = await conn.execute(
                """
                SELECT unnest(procrastinate_defer_jobs_v2(ARRAY[
                    ROW(%s, %s, %s, %s, %s, %s, %s, 'ordered')::procrastinate_job_to_defer_v2
                ])) AS id
                """,
                [queue, task_name, priority, lock, queueing_lock, Jsonb(args), scheduled_at],
            )
            row = await cur.fetchone()
    except errors.UniqueViolation:
        return None
    return row["id"] if isinstance(row, dict) else row[0]
