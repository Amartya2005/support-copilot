"""Worker tasks. Run with:  procrastinate --app=copilot.queue.app worker

process_ticket runs the LangGraph case graph over one ticket. Intake queues it in the same
transaction as the ticket, with the ticket as the job lock, so one ticket is never worked
on by two workers at once. A failed attempt is retried with backoff and resumes from the
last checkpoint; when the retries run out, the ticket goes to a person.
"""

from __future__ import annotations

import asyncio
import logging

import psycopg
from procrastinate import JobContext, RetryStrategy
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from copilot import audit
from copilot.config import get_settings
from copilot.queue import app

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 6   # first try + 5 retries, waiting 2, 4, 8, 16, 32 s

_runner = None
_runner_lock = asyncio.Lock()


async def _connect() -> psycopg.AsyncConnection:
    return await psycopg.AsyncConnection.connect(get_settings().database_url, row_factory=dict_row)


async def get_runner():
    """The case runner, built once per worker process."""
    global _runner
    async with _runner_lock:
        if _runner is None:
            from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

            from copilot.graph.deps import build_deps
            from copilot.graph.runner import CaseRunner

            settings = get_settings()
            deps = await build_deps(settings)
            checkpoint_pool = AsyncConnectionPool(
                settings.database_url, min_size=1, max_size=5, open=False,
                kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row})
            await checkpoint_pool.open(wait=True)
            _runner = CaseRunner(deps, AsyncPostgresSaver(checkpoint_pool))
    return _runner


@app.task(name="process_ticket", queue="tickets", pass_context=True,
          retry=RetryStrategy(max_attempts=MAX_ATTEMPTS, exponential_wait=2))
async def process_ticket(context: JobContext, ticket_id: int) -> dict:
    runner = await get_runner()
    try:
        return await runner.run(ticket_id)
    except Exception as exc:
        attempts = (context.job.attempts or 0) + 1
        if attempts >= MAX_ATTEMPTS:
            log.exception("ticket %s failed after %s attempts", ticket_id, attempts)
            await runner.fail(ticket_id, f"{exc.__class__.__name__}: {exc}")
        else:
            log.warning("ticket %s attempt %s failed (%s); will retry", ticket_id, attempts, exc)
        raise


@app.periodic(cron="17 3 * * *", periodic_id="nightly_audit_check")
@app.task(name="verify_audit_chains", queue="maintenance", queueing_lock="verify_audit_chains")
async def verify_audit_chains(timestamp: int) -> dict:
    """Nightly: re-walk every audit hash chain, look for actions without a matching
    authorisation, and record the result as a system event."""
    from copilot.actions.executor import unauthorised_actions

    async with await _connect() as conn, conn.transaction():
        result = await audit.verify_all_chains(conn)
        result["unauthorised_actions"] = [a["id"] for a in await unauthorised_actions(conn)]
        result["ok"] = result["ok"] and not result["unauthorised_actions"]
        await audit.record(conn, ticket_id=None, actor_type="system", actor_id="audit-verifier",
                           event_type="integrity_checked", payload=result)
    if result["ok"]:
        log.info("audit chains intact (%s checked)", result["chains_checked"])
    else:
        log.error("INTEGRITY CHECK FAILED: broken chains %s, unauthorised actions %s",
                  result["broken"], result["unauthorised_actions"])
    return result
