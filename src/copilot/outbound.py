"""Replies to customers (milestone 5).

A reply is queued in the same transaction as the decision to send it (an auto-resolution, or
a person's reply), as an outbound message with delivery_status 'pending' and a job. The
`deliver_message` job then sends it through the ticket's channel:

  * email and web form: an email through SMTP (Mailpit in the demo). Each one carries its
    own Message-ID, stored as the message's external_id, plus In-Reply-To and References to
    the customer's messages and the ticket number in the subject, so the customer's answer
    threads back onto the same ticket;
  * chat: the widget reads the session's messages with a token issued at intake, so marking
    the message sent is the delivery.

Delivery is at least once: if the SMTP server accepted a message and the worker died before
recording it, the retry sends it again with the same Message-ID, which mail clients show once.
"""

from __future__ import annotations

import asyncio
import logging
import re
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import format_datetime, formataddr, make_msgid
from typing import Protocol

from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from copilot import audit
from copilot.config import Settings
from copilot.queue import defer_in_transaction

log = logging.getLogger(__name__)

_TAG = re.compile(r"\s*\[T-\d{6}\]\s*")
_RE = re.compile(r"^\s*((re|aw|sv|antw)\s*:\s*)+", re.I)


class Mailer(Protocol):
    async def send(self, message: EmailMessage) -> None: ...


class SmtpMailer:
    """Sends through an SMTP relay. smtplib is blocking, so it runs in a thread."""

    def __init__(self, settings: Settings) -> None:
        self.s = settings

    async def send(self, message: EmailMessage) -> None:
        await asyncio.to_thread(self._send, message)

    def _send(self, message: EmailMessage) -> None:
        with smtplib.SMTP(self.s.smtp_host, self.s.smtp_port, timeout=self.s.smtp_timeout_seconds) as smtp:
            if self.s.smtp_starttls:
                smtp.starttls(context=ssl.create_default_context())
            if self.s.smtp_username:
                smtp.login(self.s.smtp_username, self.s.smtp_password or "")
            smtp.send_message(message)


def _one_line(value: str | None) -> str:
    """Header values come from customers: no line breaks, so no injected headers."""
    return " ".join((value or "").split())


def reply_subject(subject: str | None, ref: str) -> str:
    base = _RE.sub("", _TAG.sub(" ", _one_line(subject))).strip() or "Your support request"
    return f"Re: {base[:200]} [{ref}]"


async def queue_reply(conn: AsyncConnection, *, ticket_id: int, body: str, author: str,
                      settings: Settings) -> int:
    """Store the reply as a pending outbound message and queue its delivery, in the caller's
    transaction. Returns the message id."""
    cur = await conn.execute("SELECT channel, contact_email, subject, ref FROM support.tickets "
                             "WHERE id = %s", [ticket_id])
    t = await cur.fetchone()
    by_email = t["channel"] != "chat"
    domain = settings.support_address.rsplit("@", 1)[-1]
    cur = await conn.execute(
        "INSERT INTO support.messages (ticket_id, direction, channel, author, body, external_id, "
        "delivery_status, recipient, subject) VALUES (%s, 'outbound', %s, %s, %s, %s, 'pending', %s, %s) "
        "RETURNING id",
        [ticket_id, t["channel"], author, body, make_msgid(domain=domain) if by_email else None,
         t["contact_email"], reply_subject(t["subject"], t["ref"]) if by_email else None])
    message_id = (await cur.fetchone())["id"]
    key = f"message:{message_id}"
    await defer_in_transaction(conn, "deliver_message", {"message_id": message_id},
                               queue=settings.outbound_queue, lock=key, queueing_lock=key)
    return message_id


def build_email(row: dict, references: list[str], settings: Settings) -> EmailMessage:
    message = EmailMessage()
    message["From"] = formataddr((settings.support_name, settings.support_address))
    message["To"] = formataddr((_one_line(row["contact_name"]), row["recipient"]))
    message["Subject"] = row["subject"]
    message["Message-ID"] = row["external_id"]
    message["Date"] = format_datetime(row["created_at"])
    if references:
        message["In-Reply-To"] = references[-1]
        message["References"] = " ".join(references[-20:])
    message.set_content(row["body"])
    return message


async def deliver(pool: AsyncConnectionPool, mailer: Mailer, settings: Settings, message_id: int) -> str:
    """Send one pending reply. Raises on a failed send, so the job retries."""
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT m.*, t.contact_name FROM support.messages m JOIN support.tickets t ON t.id = m.ticket_id "
            "WHERE m.id = %s", [message_id])
        row = await cur.fetchone()
        if row is None or row["delivery_status"] != "pending":
            return "skipped"
        cur = await conn.execute(
            "SELECT external_id FROM support.messages WHERE ticket_id = %s AND direction = 'inbound' "
            "AND channel = 'email' AND external_id IS NOT NULL ORDER BY created_at, id", [row["ticket_id"]])
        references = [r["external_id"] for r in await cur.fetchall()]

    via = "chat" if row["channel"] == "chat" else "email"
    if via == "email":
        try:
            await mailer.send(build_email(row, references, settings))
        except Exception as exc:
            async with pool.connection() as conn:
                await conn.execute(
                    "UPDATE support.messages SET delivery_attempts = delivery_attempts + 1, "
                    "delivery_error = %s WHERE id = %s",
                    [f"{exc.__class__.__name__}: {exc}"[:500], message_id])
            raise

    async with pool.connection() as conn, conn.transaction():
        cur = await conn.execute(
            "UPDATE support.messages SET delivery_status = 'sent', delivered_at = now(), "
            "delivery_error = NULL, "
            "delivery_attempts = delivery_attempts + 1 WHERE id = %s AND delivery_status = 'pending' "
            "RETURNING id", [message_id])
        if await cur.fetchone() is None:
            return "skipped"
        await audit.record(conn, ticket_id=row["ticket_id"], actor_type="system", actor_id="delivery",
                           event_type="delivered", payload={
                               "message_id": message_id, "via": via, "to": row["recipient"],
                               "external_id": row["external_id"]})
    return "sent"


async def give_up(pool: AsyncConnectionPool, message_id: int, error: str) -> None:
    """Retries are spent: the customer never got the reply, so a person takes the ticket."""
    async with pool.connection() as conn, conn.transaction():
        cur = await conn.execute(
            "UPDATE support.messages SET delivery_status = 'failed', delivery_error = %s "
            "WHERE id = %s AND delivery_status = 'pending' RETURNING ticket_id", [error[:500], message_id])
        row = await cur.fetchone()
        if row is None:
            return
        tid = row["ticket_id"]
        await audit.record(conn, ticket_id=tid, actor_type="system", actor_id="delivery",
                           event_type="delivery_failed",
                           payload={"message_id": message_id, "error": error[:500]})
        # Nothing may close a ticket whose answer never arrived.
        await conn.execute("UPDATE support.follow_ups SET status = 'cancelled', "
                           "outcome = 'reply not delivered', "
                           "decided_at = now() WHERE ticket_id = %s AND status = 'scheduled'", [tid])
        cur = await conn.execute(
            "UPDATE support.tickets SET status = 'escalated', queue = 'triage', escalated_at = now(), "
            "updated_at = now(), resolved_at = NULL, resolution_kind = NULL, escalation_reason = %s "
            "WHERE id = %s AND status <> 'escalated' RETURNING id",
            [f"The reply could not be delivered: {error[:300]}", tid])
        if await cur.fetchone():
            await audit.record(conn, ticket_id=tid, actor_type="system", actor_id="delivery",
                               event_type="escalated", payload={
                                   "queue": "triage", "code": "delivery_failed", "reason": error[:500]})
