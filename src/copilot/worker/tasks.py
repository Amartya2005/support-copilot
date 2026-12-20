"""Worker tasks. Run with:  procrastinate --app=copilot.queue.app worker

process_ticket runs the LangGraph case graph over one ticket. Intake queues it in the same
transaction as the ticket, with the ticket as the job lock, so one ticket is never worked
on by two workers at once. A failed attempt is retried with backoff and resumes from the
last checkpoint; when the retries run out, the ticket goes to a person.

resume_ticket wakes a run paused for approval; a decision in the approval inbox queues it in
the same transaction as the decision. expire_approvals runs every five minutes and hands
unanswered approvals to the next tier.

On the outbound queue (milestone 5): deliver_message sends one reply and retries with backoff,
handing the ticket to a person when the retries run out; sla_check records SLA warnings and
breaches; run_follow_up closes quiet tickets and re-checks fixes. poll_inbox reads the
support mailbox (Mailpit or IMAP) every minute.

Milestone 6: every case run is traced to Langfuse when LANGFUSE_HOST and its keys are set,
and log records are masked (emails, phone and card numbers, IBANs, IP addresses).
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
from copilot.db import open_pool
from copilot.queue import app

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 6   # first try + 5 retries, waiting 2, 4, 8, 16, 32 s
DELIVERY_ATTEMPTS = 6   # first try + 5 retries, waiting 3, 9, 27, 81, 243 s

_runner = None
_runner_lock = asyncio.Lock()
_shared: dict = {}
_shared_lock = asyncio.Lock()


_observed = False


def _observe() -> None:
    """Once per worker process: mask personal data in logs, and trace to Langfuse when it is
    configured. Spans go out in the background; each case run flushes its own at the end."""
    global _observed
    if not _observed:
        from copilot import tracing
        from copilot.masking import install_log_masking

        install_log_masking()
        tracing.install(tracing.from_settings(get_settings()))
        _observed = True


async def _resources() -> dict:
    """A pool, the adapters and the mailer for the jobs outside the case graph, built once."""
    _observe()
    async with _shared_lock:
        if not _shared:
            from copilot.adapters import build_adapters
            from copilot.outbound import SmtpMailer

            settings = get_settings()
            pool = await open_pool(settings.database_url, max_size=5)
            _shared.update(settings=settings, pool=pool, adapters=build_adapters(settings),
                           mailer=SmtpMailer(settings))
    return _shared


async def _connect() -> psycopg.AsyncConnection:
    return await psycopg.AsyncConnection.connect(get_settings().database_url, row_factory=dict_row)


async def get_runner():
    """The case runner, built once per worker process."""
    global _runner
    _observe()
    async with _runner_lock:
        if _runner is None:
            from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

            from copilot.graph.deps import build_deps
            from copilot.graph.runner import CaseRunner, checkpoint_serde

            settings = get_settings()
            deps = await build_deps(settings)
            checkpoint_pool = AsyncConnectionPool(
                settings.database_url, min_size=1, max_size=5, open=False,
                kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row})
            await checkpoint_pool.open(wait=True)
            _runner = CaseRunner(deps, AsyncPostgresSaver(checkpoint_pool, serde=checkpoint_serde()))
    return _runner


@app.task(name="process_ticket", queue="tickets", pass_context=True,
          retry=RetryStrategy(max_attempts=MAX_ATTEMPTS, exponential_wait=2))
async def process_ticket(context: JobContext, ticket_id: int) -> dict:
    return await _run_with_retries(context, ticket_id, lambda r: r.run(ticket_id))


async def _run_with_retries(context: JobContext, ticket_id: int, step) -> dict:
    runner = await get_runner()
    try:
        return await step(runner)
    except Exception as exc:
        attempts = (context.job.attempts or 0) + 1
        if attempts >= MAX_ATTEMPTS:
            log.exception("ticket %s failed after %s attempts", ticket_id, attempts)
            await runner.fail(ticket_id, f"{exc.__class__.__name__}: {exc}")
        else:
            log.warning("ticket %s attempt %s failed (%s); will retry", ticket_id, attempts, exc)
        raise


@app.task(name="resume_ticket", queue="tickets", pass_context=True,
          retry=RetryStrategy(max_attempts=MAX_ATTEMPTS, exponential_wait=2))
async def resume_ticket(context: JobContext, ticket_id: int) -> dict:
    return await _run_with_retries(context, ticket_id, lambda r: r.resume(ticket_id))


@app.periodic(cron="*/5 * * * *", periodic_id="approval_timer")
@app.task(name="expire_approvals", queue="maintenance", queueing_lock="expire_approvals")
async def expire_approvals(timestamp: int) -> dict:
    """Approvals past their expiry: ask the next tier, or wake the run to escalate."""
    from copilot.approvals import expire_due

    settings = get_settings()
    async with await _connect() as conn, conn.transaction():
        result = await expire_due(conn, escalation_role=settings.approval_escalation_role,
                                  window_minutes=settings.approval_min_window_minutes,
                                  queue=settings.worker_queue)
    if result["expired"]:
        log.info("approvals expired: %s", result)
    return result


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


# Milestone 5: replies, SLA timers, follow-ups, inbound mail -----------------------------------

@app.task(name="deliver_message", queue="outbound", pass_context=True,
          retry=RetryStrategy(max_attempts=DELIVERY_ATTEMPTS, exponential_wait=3))
async def deliver_message(context: JobContext, message_id: int) -> str:
    from copilot import outbound

    r = await _resources()
    try:
        return await outbound.deliver(r["pool"], r["mailer"], r["settings"], message_id)
    except Exception as exc:
        attempts = (context.job.attempts or 0) + 1
        if attempts >= DELIVERY_ATTEMPTS:
            log.error("message %s not delivered after %s attempts: %s", message_id, attempts, exc)
            await outbound.give_up(r["pool"], message_id, f"{exc.__class__.__name__}: {exc}")
        else:
            log.warning("message %s attempt %s failed (%s); will retry", message_id, attempts, exc)
        raise


@app.task(name="sla_check", queue="outbound",
          retry=RetryStrategy(max_attempts=MAX_ATTEMPTS, exponential_wait=2))
async def sla_check(ticket_id: int) -> dict:
    from copilot import timers

    r = await _resources()
    return await timers.sla_check(r["pool"], r["settings"], ticket_id)


@app.task(name="run_follow_up", queue="outbound",
          retry=RetryStrategy(max_attempts=MAX_ATTEMPTS, exponential_wait=4))
async def run_follow_up(follow_up_id: int) -> dict:
    """Retries cover an outage of the system it checks (the entitlements API)."""
    from copilot import timers

    r = await _resources()
    return await timers.run_follow_up(r["pool"], r["adapters"], r["settings"], follow_up_id)


@app.periodic(cron="* * * * *", periodic_id="inbox_poller")
@app.task(name="poll_inbox", queue="maintenance", queueing_lock="poll_inbox")
async def poll_inbox(timestamp: int) -> dict:
    """Read the support mailbox (INBOUND_EMAIL=mailpit or imap) and hand each email to intake."""
    from copilot.intake import mailbox
    from copilot.intake.service import IntakeService
    from copilot.intake.sla import SlaPolicy

    r = await _resources()
    settings = r["settings"]
    inbox = mailbox.build_inbox(settings)
    if inbox is None:
        return {"inbound_email": "off"}
    intake = IntakeService(r["pool"], r["adapters"].crm, SlaPolicy.from_file(settings.sla_config_path),
                           settings)
    try:
        counts = await mailbox.poll(inbox, intake, settings)
    finally:
        await inbox.aclose()
    if counts["read"]:
        log.info("inbox: %s", counts)
    return counts
