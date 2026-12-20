"""Inbound email (milestone 5): a poller that reads a mailbox and hands each message to intake.

Two mailboxes, one parser:

  * Mailpit (the demo): Mailpit catches every email sent in the stack, and test emails can be
    injected through its API. The poller reads unread messages addressed to the support
    address through Mailpit's HTTP API and marks them read.
  * IMAP (a real inbox): unseen messages in one folder, marked seen once handled.

A message is marked read only after intake has it (or has decided to skip it), so a crash
between the two re-reads it on the next poll, and intake's Message-ID dedup makes that
harmless. Mail from the support address itself and automatic replies (out-of-office,
bounces, lists) are skipped, so the Copilot never answers a robot or itself.
"""

from __future__ import annotations

import asyncio
import email
import hashlib
import imaplib
import logging
import re
from email import policy
from email.message import EmailMessage
from email.utils import getaddresses
from html.parser import HTMLParser
from typing import Protocol

import httpx

from copilot.config import Settings
from copilot.domain import InboundMessage

log = logging.getLogger(__name__)

MAX_BODY = 50_000
_MSGID = re.compile(r"<[^<>\s]+>")
_QUOTE_HEADER = re.compile(r"^\s*(On .{1,200}wrote:|-{2,}\s*Original Message\s*-{2,})\s*$", re.I)


class Skipped(Exception):
    """A message the poller reads and drops: an automatic reply, or our own mail."""


# Parsing ---------------------------------------------------------------------------------------

def parse_rfc822(raw: bytes, settings: Settings) -> InboundMessage:
    """One raw email as an intake message. Raises Skipped for mail that needs no answer."""
    msg: EmailMessage = email.message_from_bytes(raw, policy=policy.default)  # type: ignore[assignment]
    senders = getaddresses([str(msg.get("Reply-To") or msg.get("From") or "")])
    name, address = senders[0] if senders else ("", "")
    if not address or "@" not in address:
        raise Skipped("no sender address")
    if address.lower() == settings.support_address.lower():
        raise Skipped("sent by the support address")
    if why := _automatic(msg):
        raise Skipped(why)

    message_id = _first_id(msg.get("Message-ID"))
    if message_id is None:
        # No Message-ID: derive one from the content, so a re-read is still deduplicated.
        message_id = f"<{hashlib.sha256(raw).hexdigest()[:40]}@no-message-id.invalid>"
    references = _MSGID.findall(str(msg.get("References") or ""))[-100:]
    subject = " ".join(str(msg.get("Subject") or "").split())[:500] or None
    body = _text(msg) or subject or "(empty message)"
    return InboundMessage(channel="email", sender_email=address, sender_name=name or None,
                          subject=subject, body=body[:MAX_BODY], external_id=message_id[:500],
                          in_reply_to=_first_id(msg.get("In-Reply-To")), references=references)


def _automatic(msg: EmailMessage) -> str | None:
    auto = str(msg.get("Auto-Submitted") or "no").strip().lower()
    if auto != "no":
        return f"Auto-Submitted: {auto}"
    precedence = str(msg.get("Precedence") or "").strip().lower()
    if precedence in ("bulk", "junk", "list", "auto_reply"):
        return f"Precedence: {precedence}"
    for header in ("X-Autoreply", "X-Autorespond", "List-Id"):
        if msg.get(header) is not None:
            return f"{header} present"
    if str(msg.get("Content-Type", "")).lower().startswith("multipart/report"):
        return "delivery report"
    return None


def _first_id(value) -> str | None:
    found = _MSGID.findall(str(value or ""))
    return found[0][:500] if found else None


def _text(msg: EmailMessage) -> str:
    part = msg.get_body(preferencelist=("plain", "html"))
    if part is None:
        return ""
    try:
        content = part.get_content()
    except (LookupError, ValueError):
        payload = part.get_payload(decode=True) or b""
        content = payload.decode("utf-8", errors="replace")
    if part.get_content_type() == "text/html":
        content = _html_text(content)
    return _without_quoted_history(content).strip()


def _without_quoted_history(text: str) -> str:
    """The customer's new words: drop the quoted thread below 'On ... wrote:' and '>' lines."""
    kept: list[str] = []
    for line in text.replace("\r\n", "\n").split("\n"):
        if _QUOTE_HEADER.match(line):
            break
        if line.lstrip().startswith(">"):
            continue
        kept.append(line.rstrip())
    return "\n".join(kept)


class _HtmlText(HTMLParser):
    _BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "blockquote"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "head"):
            self._skip += 1
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "head") and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def _html_text(html: str) -> str:
    parser = _HtmlText()
    parser.feed(html)
    return re.sub(r"\n{3,}", "\n\n", "".join(parser.parts))


# Mailboxes -------------------------------------------------------------------------------------

class Inbox(Protocol):
    async def fetch(self, limit: int) -> list[tuple[str, bytes]]: ...
    async def mark_read(self, ids: list[str]) -> None: ...


class MailpitInbox:
    """Unread messages to the support address, through Mailpit's HTTP API."""

    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None) -> None:
        self.s = settings
        self.client = client or httpx.AsyncClient(base_url=settings.mailpit_url, timeout=10)

    async def fetch(self, limit: int) -> list[tuple[str, bytes]]:
        r = await self.client.get("/api/v1/search", params={
            "query": f'is:unread to:"{self.s.support_address}"', "limit": limit})
        r.raise_for_status()
        out = []
        for m in r.json().get("messages", []):
            raw = await self.client.get(f"/api/v1/message/{m['ID']}/raw")
            raw.raise_for_status()
            out.append((m["ID"], raw.content))
        return out

    async def mark_read(self, ids: list[str]) -> None:
        if ids:
            r = await self.client.put("/api/v1/messages", json={"IDs": ids, "Read": True})
            r.raise_for_status()

    async def aclose(self) -> None:
        await self.client.aclose()


class ImapInbox:
    """Unseen messages in one IMAP folder. imaplib is blocking, so each call runs in a thread
    with its own connection."""

    def __init__(self, settings: Settings) -> None:
        if not (settings.imap_host and settings.imap_username):
            raise ValueError("INBOUND_EMAIL=imap needs IMAP_HOST and IMAP_USERNAME")
        self.s = settings

    def _connect(self) -> imaplib.IMAP4_SSL:
        imap = imaplib.IMAP4_SSL(self.s.imap_host, self.s.imap_port, timeout=30)
        imap.login(self.s.imap_username, self.s.imap_password or "")
        imap.select(self.s.imap_folder)
        return imap

    def _fetch(self, limit: int) -> list[tuple[str, bytes]]:
        imap = self._connect()
        try:
            _, data = imap.uid("SEARCH", None, "UNSEEN")
            uids = (data[0] or b"").split()[:limit]
            out = []
            for uid in uids:
                # BODY.PEEK leaves the message unseen until intake has it.
                _, parts = imap.uid("FETCH", uid, "(BODY.PEEK[])")
                raw = next((p[1] for p in parts if isinstance(p, tuple)), None)
                if raw:
                    out.append((uid.decode(), raw))
            return out
        finally:
            imap.logout()

    def _mark(self, ids: list[str]) -> None:
        imap = self._connect()
        try:
            imap.uid("STORE", ",".join(ids), "+FLAGS", r"(\Seen)")
        finally:
            imap.logout()

    async def fetch(self, limit: int) -> list[tuple[str, bytes]]:
        return await asyncio.to_thread(self._fetch, limit)

    async def mark_read(self, ids: list[str]) -> None:
        if ids:
            await asyncio.to_thread(self._mark, ids)

    async def aclose(self) -> None:
        return None


def build_inbox(settings: Settings) -> MailpitInbox | ImapInbox | None:
    if settings.inbound_email == "mailpit":
        return MailpitInbox(settings)
    if settings.inbound_email == "imap":
        return ImapInbox(settings)
    return None


# Polling ---------------------------------------------------------------------------------------

async def poll(inbox: Inbox, intake, settings: Settings) -> dict:
    """Read one batch: each message goes to intake, then is marked read. A message intake
    could not take (a database error) stays unread and is tried again on the next poll."""
    from copilot.intake.service import IntakeRejected

    counts = {"read": 0, "received": 0, "skipped": 0, "rejected": 0, "failed": 0}
    done: list[str] = []
    for mail_id, raw in await inbox.fetch(settings.inbound_batch_size):
        counts["read"] += 1
        try:
            msg = parse_rfc822(raw, settings)
            await intake.receive(msg)
            counts["received"] += 1
        except Skipped as exc:
            log.info("inbound mail %s skipped: %s", mail_id, exc)
            counts["skipped"] += 1
        except (IntakeRejected, ValueError) as exc:
            log.warning("inbound mail %s rejected: %s", mail_id, exc)
            counts["rejected"] += 1
        except Exception:
            log.exception("inbound mail %s failed; it stays unread", mail_id)
            counts["failed"] += 1
            continue
        done.append(mail_id)
    await inbox.mark_read(done)
    return counts
