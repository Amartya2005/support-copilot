"""Worker tasks. Run with:  procrastinate --app=copilot.queue.app worker

process_ticket is where the LangGraph case graph runs (milestone 2). In milestone 1 the
job is queued by intake in the same transaction as the ticket, and the worker only
confirms it can load the ticket, so the queue and locking can be exercised end to end.
"""

from __future__ import annotations

import logging

import psycopg
from psycopg.rows import dict_row

from copilot import audit
from copilot.config import get_settings
from copilot.queue import app

log = logging.getLogger(__name__)


async def _connect() -> psycopg.AsyncConnection:
    return await psycopg.AsyncConnection.connect(get_settings().database_url, row_factory=dict_row)


@app.task(name="process_ticket", queue="tickets", retry=3)
async def process_ticket(ticket_id: int) -> None:
    async with await _connect() as conn:
        cur = await conn.execute("SELECT id, ref, status FROM support.tickets WHERE id = %s",
                                 [ticket_id])
        ticket = await cur.fetchone()
    if ticket is None:
        log.error("process_ticket: ticket %s does not exist", ticket_id)
        return
    log.info("process_ticket: %s is %s; the case graph arrives in milestone 2",
             ticket["ref"], ticket["status"])


@app.periodic(cron="17 3 * * *", periodic_id="nightly_audit_check")
@app.task(name="verify_audit_chains", queue="maintenance", queueing_lock="verify_audit_chains")
async def verify_audit_chains(timestamp: int) -> dict:
    """Nightly: re-walk every audit hash chain and record the result as a system event."""
    async with await _connect() as conn, conn.transaction():
        result = await audit.verify_all_chains(conn)
        await audit.record(conn, ticket_id=None, actor_type="system", actor_id="audit-verifier",
                           event_type="integrity_checked", payload=result)
    if result["ok"]:
        log.info("audit chains intact (%s checked)", result["chains_checked"])
    else:
        log.error("AUDIT CHAIN BROKEN: %s", result["broken"])
    return result
