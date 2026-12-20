"""Intake: one canonical ticket from any channel.

For every inbound message, intake
  * drops re-delivered email (same Message-ID) without creating anything,
  * threads replies onto their ticket (In-Reply-To/References, a [T-000123] subject tag,
    or the chat session), and reopens a recently resolved ticket,
  * looks the sender up in the CRM: tier is a fact from the CRM, never read from the text,
  * detects the language and computes the SLA deadline from tier and priority,
  * writes the ticket, the message, the audit event and the processing job in ONE
    transaction, so none of them can exist without the others.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from psycopg import AsyncConnection, errors
from psycopg_pool import AsyncConnectionPool

from copilot import audit, timers
from copilot.adapters import AdapterError, AdapterUnavailable, CrmAdapter
from copilot.adapters.crm import ContactLookup
from copilot.config import Settings
from copilot.domain import InboundMessage
from copilot.intake.language import detect_language
from copilot.intake.sla import SlaPolicy
from copilot.queue import defer_in_transaction

log = logging.getLogger(__name__)

ACTOR = "intake"
INITIAL_PRIORITY = "normal"  # triage may raise it; the SLA is then recomputed
_REF_IN_SUBJECT = re.compile(r"\[(T-\d{6})\]")


class IntakeRejected(Exception):
    """The message cannot be accepted as sent (for example a chat session owned by someone else)."""


@dataclass
class IntakeResult:
    ticket_id: int
    ref: str
    status: str
    sla_due_at: datetime
    created: bool
    deduplicated: bool = False
    reopened: bool = False
    job_id: int | None = None


@dataclass
class _Sender:
    lookup: ContactLookup | None
    tier: str
    tier_source: str
    crm_error: str | None


class IntakeService:
    def __init__(
        self,
        pool: AsyncConnectionPool,
        crm: CrmAdapter,
        sla: SlaPolicy,
        settings: Settings,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._pool = pool
        self._crm = crm
        self._sla = sla
        self._settings = settings
        self._clock = clock

    async def receive(self, msg: InboundMessage) -> IntakeResult:
        if msg.external_id and (dup := await self._find_duplicate(msg.external_id)):
            return dup

        # Network calls and CPU work happen before the transaction opens.
        sender = await self._lookup_sender(msg.sender_email)
        language, confidence = detect_language(
            f"{msg.subject or ''}\n{msg.body}",
            self._settings.detect_languages,
            self._settings.language_min_confidence,
        )

        for attempt in range(2):
            try:
                async with self._pool.connection() as conn, conn.transaction():
                    thread, related = await self._find_thread(conn, msg, sender)
                    if thread is not None:
                        return await self._append(conn, thread, msg)
                    return await self._create(conn, msg, sender, language, confidence, related)
            except errors.UniqueViolation:
                # A concurrent request created the same email or chat session first. Its
                # transaction has committed, so a second pass finds it.
                if attempt == 1:
                    raise
                if msg.external_id and (dup := await self._find_duplicate(msg.external_id)):
                    return dup
        raise AssertionError("unreachable")

    # Steps ----------------------------------------------------------------------------------

    async def _find_duplicate(self, external_id: str) -> IntakeResult | None:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "SELECT t.id, t.ref, t.status, t.sla_due_at FROM support.messages m "
                "JOIN support.tickets t ON t.id = m.ticket_id WHERE m.external_id = %s",
                [external_id])
            row = await cur.fetchone()
        if row is None:
            return None
        return IntakeResult(ticket_id=row["id"], ref=row["ref"], status=row["status"],
                            sla_due_at=row["sla_due_at"], created=False, deduplicated=True)

    async def _lookup_sender(self, email: str) -> _Sender:
        try:
            lookup = await self._crm.lookup_contact(email)
        except (AdapterUnavailable, AdapterError) as exc:
            # Intake never blocks on the CRM: the ticket is created with an unknown tier and
            # the strictest default SLA, and the reason is recorded in the audit event.
            log.warning("CRM lookup failed for intake: %s", exc)
            return _Sender(None, "unknown", "crm_unavailable", str(exc))
        if lookup is None:
            return _Sender(None, "unknown", "not_found", None)
        return _Sender(lookup, lookup.customer.tier, "crm", None)

    async def _find_thread(
        self, conn: AsyncConnection, msg: InboundMessage, sender: _Sender
    ) -> tuple[dict | None, int | None]:
        """Returns (ticket to append to, related older ticket for a new one)."""
        row: dict | None = None
        if msg.channel == "email":
            ids = [i for i in [msg.in_reply_to, *msg.references] if i]
            if ids:
                cur = await conn.execute(
                    "SELECT t.* FROM support.messages m JOIN support.tickets t ON t.id = m.ticket_id "
                    "WHERE m.external_id = ANY(%s) ORDER BY m.created_at DESC LIMIT 1 "
                    "FOR UPDATE OF t", [ids])
                row = await cur.fetchone()
            if row is None and msg.subject and (m := _REF_IN_SUBJECT.search(msg.subject)):
                cur = await conn.execute(
                    "SELECT * FROM support.tickets WHERE ref = %s FOR UPDATE", [m.group(1)])
                row = await cur.fetchone()
        elif msg.channel == "chat" and msg.chat_session_id:
            cur = await conn.execute(
                "SELECT * FROM support.tickets WHERE chat_session_id = %s FOR UPDATE",
                [msg.chat_session_id])
            row = await cur.fetchone()

        if row is None:
            return None, None

        # Only the ticket's own customer may add to it: a guessed Message-ID or ticket number
        # must not let a stranger read or steer someone else's case.
        same_contact = row["contact_email"].lower() == msg.sender_email
        same_customer = (sender.lookup is not None and row["customer_id"] is not None
                         and row["customer_id"] == sender.lookup.customer.id)
        if not (same_contact or same_customer):
            if msg.channel == "chat":
                raise IntakeRejected("this chat session belongs to a different customer")
            return None, None

        if row["status"] in ("resolved", "closed") and msg.channel != "chat":
            ended = row["resolved_at"] or row["closed_at"] or row["updated_at"]
            if self._clock() - ended > timedelta(days=self._settings.reopen_window_days):
                return None, row["id"]  # too old to reopen: new ticket, linked
        return row, None

    async def _create(
        self,
        conn: AsyncConnection,
        msg: InboundMessage,
        sender: _Sender,
        language: str | None,
        confidence: float,
        related_ticket_id: int | None,
    ) -> IntakeResult:
        now = self._clock()
        sla_due_at = self._sla.due_at(sender.tier, INITIAL_PRIORITY, now)
        contact_name = msg.sender_name or (sender.lookup.contact.name if sender.lookup else None)
        cur = await conn.execute(
            """
            INSERT INTO support.tickets
                (channel, subject, contact_email, contact_name, customer_id, tier, tier_source,
                 priority, language, language_confidence, chat_session_id, sla_due_at,
                 sla_started_at, created_at, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id, ref, status, sla_due_at
            """,
            [msg.channel, msg.subject, msg.sender_email, contact_name,
             sender.lookup.customer.id if sender.lookup else None, sender.tier,
             sender.tier_source, INITIAL_PRIORITY, language, confidence,
             msg.chat_session_id if msg.channel == "chat" else None, sla_due_at, now, now, now],
        )
        ticket = await cur.fetchone()
        message_id = await self._insert_message(conn, ticket["id"], msg, now)

        payload: dict[str, Any] = {
            "channel": msg.channel,
            "message_id": message_id,
            "customer_id": sender.lookup.customer.id if sender.lookup else None,
            "tier": sender.tier,
            "tier_source": sender.tier_source,
            "language": language,
            "language_confidence": confidence,
            "priority": INITIAL_PRIORITY,
            "sla_due_at": sla_due_at.isoformat(),
            "sla_minutes": int(self._sla.window(sender.tier, INITIAL_PRIORITY).total_seconds() // 60),
        }
        if sender.crm_error:
            payload["crm_error"] = sender.crm_error
        if related_ticket_id:
            payload["related_ticket_id"] = related_ticket_id
        await audit.record(conn, ticket_id=ticket["id"], actor_type="node", actor_id=ACTOR,
                           event_type="received", payload=payload)
        job_id = await self._enqueue(conn, ticket["id"])
        await timers.schedule_sla_check(conn, ticket["id"], self._settings,
                                        at=timers.stage_at(now, sla_due_at, timers.STAGES[0]))
        return IntakeResult(ticket_id=ticket["id"], ref=ticket["ref"], status=ticket["status"],
                            sla_due_at=ticket["sla_due_at"], created=True, job_id=job_id)

    async def _append(self, conn: AsyncConnection, ticket: dict, msg: InboundMessage) -> IntakeResult:
        now = self._clock()
        reopened = ticket["status"] in ("resolved", "closed")
        answered = ticket["status"] == "awaiting_customer"
        sla_due_at = ticket["sla_due_at"]
        if reopened or answered:
            # The next move is ours again: the ticket goes back to work and its SLA clock
            # starts over from this message.
            await conn.execute(
                "UPDATE support.tickets SET status = 'received', resolved_at = NULL, "
                "closed_at = NULL, resolution_kind = NULL, updated_at = %s WHERE id = %s",
                [now, ticket["id"]])
            sla_due_at = await timers.restart_sla(conn, ticket, self._sla, self._settings, now)
            if reopened:
                await audit.record(conn, ticket_id=ticket["id"], actor_type="node", actor_id=ACTOR,
                                   event_type="reopened",
                                   payload={"previous_status": ticket["status"],
                                            "sla_due_at": sla_due_at.isoformat()})
        else:
            await conn.execute("UPDATE support.tickets SET updated_at = %s WHERE id = %s",
                               [now, ticket["id"]])
        message_id = await self._insert_message(conn, ticket["id"], msg, now)
        await audit.record(conn, ticket_id=ticket["id"], actor_type="node", actor_id=ACTOR,
                           event_type="message_received",
                           payload={"channel": msg.channel, "message_id": message_id})
        job_id = await self._enqueue(conn, ticket["id"])
        return IntakeResult(ticket_id=ticket["id"], ref=ticket["ref"],
                            status="received" if reopened or answered else ticket["status"],
                            sla_due_at=sla_due_at, created=False, reopened=reopened,
                            job_id=job_id)

    async def _insert_message(self, conn: AsyncConnection, ticket_id: int, msg: InboundMessage,
                              now: datetime) -> int:
        cur = await conn.execute(
            """
            INSERT INTO support.messages
                (ticket_id, direction, channel, author, body, external_id, in_reply_to, created_at)
            VALUES (%s, 'inbound', %s, %s, %s, %s, %s, %s)
            RETURNING id
            """,
            [ticket_id, msg.channel, msg.sender_email, msg.body, msg.external_id,
             msg.in_reply_to, now],
        )
        return (await cur.fetchone())["id"]

    async def _enqueue(self, conn: AsyncConnection, ticket_id: int) -> int | None:
        key = f"ticket:{ticket_id}"
        return await defer_in_transaction(
            conn, "process_ticket", {"ticket_id": ticket_id},
            queue=self._settings.worker_queue, lock=key, queueing_lock=key)
