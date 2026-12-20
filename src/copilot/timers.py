"""SLA timers and follow-ups (milestone 5): deferred Procrastinate jobs, in the same database.

SLA. A ticket's window runs from sla_started_at (its creation, or the customer's latest
answer or reopen) to sla_due_at. `sla_check` records each stage
it has passed: a warning at 50% and at 80%, and at 100% a breach, which raises the priority one
step and hands the ticket to the next tier (settings.sla_breach_queue). It then schedules
itself for the next stage. The stage reached is stored on the ticket, so a check that runs
twice, or early, records nothing twice; a check for a ticket that is resolved, closed or
waiting on the customer does nothing. Intake schedules the first check; a priority change or
a restarted clock replaces the waiting check, which then reschedules from the new deadline.

Follow-ups. `close_if_quiet` closes a resolved ticket the customer has not answered within the
quiet period (an answer reopens the ticket at intake, which makes the follow-up moot).
`confirm_access` looks at a restored workspace again a little later and hands the ticket back
to a person if it is suspended again.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from copilot import audit
from copilot.adapters import Adapters
from copilot.config import Settings
from copilot.graph.state import PRIORITY_ORDER
from copilot.intake.sla import SlaPolicy
from copilot.queue import defer_in_transaction

log = logging.getLogger(__name__)

STAGES = (50, 80, 100)
# The clock stops while the ticket is finished or the next move is the customer's.
STOPPED = {"resolved", "closed", "awaiting_customer"}
# At a breach these become the next tier's; a ticket being worked or waiting on an approval
# keeps its status (the run, or the approval's own expiry, hands it over).
TAKE_OVER = {"received", "draft_ready", "escalated"}


def stage_at(started_at: datetime, due_at: datetime, stage: int) -> datetime:
    return started_at + (due_at - started_at) * (stage / 100)


async def schedule_sla_check(conn: AsyncConnection, ticket_id: int, settings: Settings,
                             at: datetime | None = None, *, replace: bool = False) -> None:
    """Queue the ticket's next SLA check. One check waits per ticket (queueing lock); with
    replace, a waiting one is withdrawn first, for when the deadline itself moved."""
    key = f"sla:{ticket_id}"
    if replace:
        await cancel_sla_checks(conn, ticket_id)
    await defer_in_transaction(conn, "sla_check", {"ticket_id": ticket_id}, queue=settings.outbound_queue,
                               lock=key, queueing_lock=key, scheduled_at=at)


async def cancel_sla_checks(conn: AsyncConnection, ticket_id: int) -> None:
    """Withdraw the ticket's waiting SLA check (the running one, if any, is not touched)."""
    cur = await conn.execute("SELECT id FROM procrastinate_jobs WHERE queueing_lock = %s AND status = 'todo'",
                             [f"sla:{ticket_id}"])
    for row in await cur.fetchall():
        await conn.execute("SELECT procrastinate_cancel_job_v1(%s, false, true)", [row["id"]])


async def restart_sla(conn: AsyncConnection, ticket: dict, policy: SlaPolicy, settings: Settings,
                      now: datetime) -> datetime:
    """Start the clock again: the customer answered, or reopened a finished ticket."""
    due = policy.due_at(ticket["tier"], ticket["priority"], now)
    await conn.execute(
        "UPDATE support.tickets SET sla_started_at = %s, sla_due_at = %s, sla_stage = 0, "
        "sla_breached_at = NULL WHERE id = %s", [now, due, ticket["id"]])
    await schedule_sla_check(conn, ticket["id"], settings, at=stage_at(now, due, STAGES[0]), replace=True)
    return due


async def sla_check(pool: AsyncConnectionPool, settings: Settings, ticket_id: int,
                    now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    async with pool.connection() as conn, conn.transaction():
        cur = await conn.execute(
            "SELECT id, status, priority, queue, sla_started_at, sla_due_at, sla_stage, escalation_reason "
            "FROM support.tickets WHERE id = %s FOR UPDATE", [ticket_id])
        t = await cur.fetchone()
        if t is None or t["status"] in STOPPED:
            return {"ticket_id": ticket_id, "stopped": t["status"] if t else "no such ticket"}
        started, due = t["sla_started_at"], t["sla_due_at"]
        passed = [s for s in STAGES if s > t["sla_stage"] and now >= stage_at(started, due, s)]
        for stage in passed:
            if stage < 100:
                await audit.record(conn, ticket_id=ticket_id, actor_type="system", actor_id="sla-timer",
                                   event_type="sla_warning", payload={
                                       "stage": stage, "sla_due_at": due.isoformat(),
                                       "status": t["status"], "queue": t["queue"]})
            else:
                await _breach(conn, t, settings)
        reached = passed[-1] if passed else t["sla_stage"]
        if passed:
            await conn.execute("UPDATE support.tickets SET sla_stage = %s WHERE id = %s",
                               [reached, ticket_id])
        nxt = next((s for s in STAGES if s > reached), None)
        if nxt is None:
            await cancel_sla_checks(conn, ticket_id)
        else:
            # This check has just read the current deadline, so its plan wins over any waiting one.
            await schedule_sla_check(conn, ticket_id, settings, at=max(stage_at(started, due, nxt), now),
                                     replace=True)
    return {"ticket_id": ticket_id, "stages": passed, "next": nxt}


async def _breach(conn: AsyncConnection, t: dict, settings: Settings) -> None:
    before = t["priority"]
    after = PRIORITY_ORDER[min(PRIORITY_ORDER.index(before) + 1, len(PRIORITY_ORDER) - 1)]
    handed = t["status"] in TAKE_OVER
    queue = settings.sla_breach_queue if handed else t["queue"]
    reason = "SLA breached" + (f"; {t['escalation_reason']}" if t["escalation_reason"] else "")
    if handed:
        await conn.execute(
            "UPDATE support.tickets SET priority = %s, sla_breached_at = now(), status = 'escalated', "
            "queue = %s, escalation_reason = %s, escalated_at = coalesce(escalated_at, now()), "
            "updated_at = now() WHERE id = %s", [after, queue, reason[:1000], t["id"]])
    else:
        await conn.execute("UPDATE support.tickets SET priority = %s, sla_breached_at = now(), "
                           "updated_at = now() WHERE id = %s", [after, t["id"]])
    await audit.record(conn, ticket_id=t["id"], actor_type="system", actor_id="sla-timer",
                       event_type="sla_breached", payload={
                           "sla_due_at": t["sla_due_at"].isoformat(), "status": t["status"],
                           "priority_before": before, "priority_after": after,
                           "queue_before": t["queue"], "queue_after": queue})


# Follow-ups ----------------------------------------------------------------------------------

async def schedule_follow_up(conn: AsyncConnection, *, ticket_id: int, kind: str, due_at: datetime,
                             settings: Settings, run_id: int | None = None,
                             detail: dict[str, Any] | None = None) -> int:
    cur = await conn.execute(
        "INSERT INTO support.follow_ups (ticket_id, run_id, kind, due_at, detail) "
        "VALUES (%s, %s, %s, %s, %s) RETURNING id", [ticket_id, run_id, kind, due_at, Jsonb(detail or {})])
    follow_up_id = (await cur.fetchone())["id"]
    await audit.record(conn, ticket_id=ticket_id, actor_type="system", actor_id="follow-ups",
                       event_type="follow_up_scheduled", payload={
                           "follow_up_id": follow_up_id, "kind": kind, "due_at": due_at.isoformat(),
                           **(detail or {})})
    key = f"follow_up:{follow_up_id}"
    await defer_in_transaction(conn, "run_follow_up", {"follow_up_id": follow_up_id},
                               queue=settings.outbound_queue, lock=key, queueing_lock=key,
                               scheduled_at=due_at)
    return follow_up_id


async def schedule_after_reply(conn: AsyncConnection, *, ticket_id: int, settings: Settings,
                               run_id: int | None = None, restored_workspaces: list[str] = ()) -> None:
    """What a resolving reply sets up: closing the ticket if the customer stays quiet, and a
    second look at every workspace whose access was restored."""
    now = datetime.now(UTC)
    for workspace_id in restored_workspaces:
        await schedule_follow_up(conn, ticket_id=ticket_id, kind="confirm_access", settings=settings,
                                 run_id=run_id, due_at=now + timedelta(minutes=settings.access_check_minutes),
                                 detail={"workspace_id": workspace_id})
    await schedule_follow_up(conn, ticket_id=ticket_id, kind="close_if_quiet", settings=settings,
                             run_id=run_id, due_at=now + timedelta(hours=settings.follow_up_quiet_hours))


async def run_follow_up(pool: AsyncConnectionPool, adapters: Adapters, settings: Settings,
                        follow_up_id: int) -> dict[str, Any]:
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT f.*, t.customer_id FROM support.follow_ups f "
            "JOIN support.tickets t ON t.id = f.ticket_id "
            "WHERE f.id = %s", [follow_up_id])
        f = await cur.fetchone()
    if f is None or f["status"] != "scheduled":
        return {"follow_up_id": follow_up_id, "skipped": f["status"] if f else "no such follow-up"}
    workspace = None
    if f["kind"] == "confirm_access":
        # Read the system before the transaction; an outage raises and the job retries.
        workspaces = await adapters.entitlements.workspaces(f["customer_id"]) if f["customer_id"] else []
        workspace = next((w for w in workspaces if w["id"] == f["detail"].get("workspace_id")), None)

    async with pool.connection() as conn, conn.transaction():
        cur = await conn.execute("SELECT * FROM support.follow_ups WHERE id = %s FOR UPDATE", [follow_up_id])
        f = await cur.fetchone()
        if f["status"] != "scheduled":
            return {"follow_up_id": follow_up_id, "skipped": f["status"]}
        cur = await conn.execute("SELECT * FROM support.tickets WHERE id = %s FOR UPDATE", [f["ticket_id"]])
        t = await cur.fetchone()
        if f["kind"] == "close_if_quiet":
            status, outcome = await _close_if_quiet(conn, f, t)
        else:
            status, outcome = await _confirm_access(conn, f, t, workspace)
        if status == "scheduled":
            # Not yet decidable: look again in an hour (the queueing lock is free, this job runs).
            key = f"follow_up:{follow_up_id}"
            await defer_in_transaction(conn, "run_follow_up", {"follow_up_id": follow_up_id},
                                       queue=settings.outbound_queue, lock=key, queueing_lock=key,
                                       scheduled_at=datetime.now(UTC) + timedelta(hours=1))
            return {"follow_up_id": follow_up_id, "status": status, "outcome": outcome}
        await conn.execute("UPDATE support.follow_ups SET status = %s, outcome = %s, decided_at = now() "
                           "WHERE id = %s", [status, outcome, follow_up_id])
        await audit.record(conn, ticket_id=t["id"], actor_type="system", actor_id="follow-ups",
                           event_type="follow_up_done", payload={
                               "follow_up_id": follow_up_id, "kind": f["kind"], "status": status,
                               "outcome": outcome})
    return {"follow_up_id": follow_up_id, "status": status, "outcome": outcome}


async def _close_if_quiet(conn: AsyncConnection, f: dict, t: dict) -> tuple[str, str]:
    if t["status"] != "resolved":
        # The customer answered (intake reopened the ticket) or a person took it over.
        return "cancelled", f"ticket is {t['status']}"
    cur = await conn.execute(
        "SELECT count(*) FILTER (WHERE direction = 'inbound' AND created_at > %s) AS answers, "
        "count(*) FILTER (WHERE direction = 'outbound' AND delivery_status = 'pending') AS unsent "
        "FROM support.messages WHERE ticket_id = %s", [f["created_at"], t["id"]])
    counts = await cur.fetchone()
    if counts["answers"]:
        return "cancelled", "the customer answered"
    if counts["unsent"]:
        return "scheduled", "a reply is still being delivered"
    await conn.execute("UPDATE support.tickets SET status = 'closed', closed_at = now(), updated_at = now() "
                       "WHERE id = %s", [t["id"]])
    await audit.record(conn, ticket_id=t["id"], actor_type="system", actor_id="follow-ups",
                       event_type="closed", payload={"reason": "no answer from the customer",
                                                     "follow_up_id": f["id"]})
    return "done", "closed: no answer from the customer"


async def _confirm_access(conn: AsyncConnection, f: dict, t: dict, workspace: dict | None) -> tuple[str, str]:
    wid = f["detail"].get("workspace_id")
    if workspace is not None and workspace["status"] == "active":
        return "done", f"workspace {wid} is active"
    why = (f"workspace {wid} is suspended again ({workspace.get('suspended_reason')})"
           if workspace else f"workspace {wid} was not found")
    reopened = t["status"] in ("resolved", "closed")
    await conn.execute(
        "UPDATE support.tickets SET status = 'escalated', queue = 'support', escalated_at = now(), "
        "updated_at = now(), resolved_at = CASE WHEN %s THEN NULL ELSE resolved_at END, "
        "closed_at = CASE WHEN %s THEN NULL ELSE closed_at END, escalation_reason = %s WHERE id = %s",
        [reopened, reopened, f"Access check after the fix: {why}", t["id"]])
    if reopened:
        await audit.record(conn, ticket_id=t["id"], actor_type="system", actor_id="follow-ups",
                           event_type="reopened", payload={"previous_status": t["status"], "reason": why})
    await audit.record(conn, ticket_id=t["id"], actor_type="system", actor_id="follow-ups",
                       event_type="escalated", payload={"queue": "support", "code": "access_regressed",
                                                        "reason": why})
    await conn.execute("UPDATE support.follow_ups SET status = 'cancelled', outcome = 'ticket reopened', "
                       "decided_at = now() WHERE ticket_id = %s AND kind = 'close_if_quiet' "
                       "AND status = 'scheduled'", [t["id"]])
    return "done", why
