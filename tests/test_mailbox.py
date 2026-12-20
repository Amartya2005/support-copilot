"""Milestone 5: inbound email. One parser for IMAP and Mailpit; automatic replies and our own
mail are dropped; a message is marked read only once intake has it."""

from __future__ import annotations

import uuid
from email.message import EmailMessage

import httpx
import pytest

from copilot.intake import mailbox
from copilot.intake.mailbox import MailpitInbox, Skipped, parse_rfc822
from copilot.intake.service import IntakeService
from copilot.intake.sla import SlaPolicy
from tests.conftest import unique_email


def raw_email(sender: str = "Maya Okafor <maya@customer.example>", *, subject: str = "Charged twice",
              body: str = "I was charged twice this month.", html: str | None = None,
              headers: dict | None = None, message_id: str | None = "<m1@customer.example>") -> bytes:
    m = EmailMessage()
    m["From"] = sender
    m["To"] = "support@copilot.example"
    m["Subject"] = subject
    if message_id:
        m["Message-ID"] = message_id
    for k, v in (headers or {}).items():
        m[k] = v
    if html is not None:
        m.set_content(html, subtype="html")
    else:
        m.set_content(body)
    return m.as_bytes()


def test_plain_email_becomes_an_intake_message(settings):
    msg = parse_rfc822(raw_email(headers={"In-Reply-To": "<out-1@copilot.example>",
                                          "References": "<a@x> <out-1@copilot.example>"}), settings)
    assert msg.channel == "email" and msg.sender_email == "maya@customer.example"
    assert msg.sender_name == "Maya Okafor" and msg.subject == "Charged twice"
    assert msg.body == "I was charged twice this month."
    assert msg.external_id == "<m1@customer.example>"
    assert msg.in_reply_to == "<out-1@copilot.example>"
    assert msg.references == ["<a@x>", "<out-1@copilot.example>"]


def test_quoted_history_is_left_out(settings):
    body = ("Still broken, sorry.\n\nOn Mon, 1 Dec 2026 at 10:00, Support <support@copilot.example> wrote:\n"
            "> I have restored access.\n> Thanks")
    assert parse_rfc822(raw_email(body=body), settings).body == "Still broken, sorry."


def test_html_only_email_is_read_as_text(settings):
    html = ("<html><head><style>p{}</style></head>"
            "<body><p>Hello</p><p>My invoice &amp; receipt</p></body></html>")
    assert parse_rfc822(raw_email(html=html), settings).body == "Hello\nMy invoice & receipt"


def test_missing_message_id_is_derived_from_the_content(settings):
    a = parse_rfc822(raw_email(message_id=None), settings)
    b = parse_rfc822(raw_email(message_id=None), settings)
    assert a.external_id == b.external_id and a.external_id.endswith("@no-message-id.invalid>")


@pytest.mark.parametrize("headers", [
    {"Auto-Submitted": "auto-replied"},
    {"Precedence": "bulk"},
    {"X-Autoreply": "yes"},
    {"List-Id": "<news.example.com>"},
])
def test_automatic_mail_is_skipped(settings, headers):
    with pytest.raises(Skipped):
        parse_rfc822(raw_email(headers=headers), settings)


def test_our_own_mail_is_skipped(settings):
    with pytest.raises(Skipped, match="support address"):
        parse_rfc822(raw_email("The Support Team <SUPPORT@copilot.example>"), settings)


class FakeInbox:
    def __init__(self, messages: list[tuple[str, bytes]]) -> None:
        self.messages = messages
        self.read: list[str] = []

    async def fetch(self, limit: int):
        return [m for m in self.messages if m[0] not in self.read][:limit]

    async def mark_read(self, ids):
        self.read += ids


async def test_poll_hands_mail_to_intake_and_marks_it_read(settings, pool, adapters, app_conn, api):
    intake = IntakeService(pool, adapters.crm, SlaPolicy.from_file(settings.sla_config_path), settings)
    sender, mid = unique_email(), f"<{uuid.uuid4()}@customer.example>"
    inbox = FakeInbox([
        ("1", raw_email(f"Pat <{sender}>", message_id=mid)),
        ("2", raw_email(f"Pat <{sender}>", headers={"Auto-Submitted": "auto-replied"},
                        message_id=f"<{uuid.uuid4()}@customer.example>")),
        ("3", raw_email(f"Pat <{sender}>", message_id=mid)),  # the same email twice
    ])
    counts = await mailbox.poll(inbox, intake, settings)
    assert counts == {"read": 3, "received": 2, "skipped": 1, "rejected": 0, "failed": 0}
    assert inbox.read == ["1", "2", "3"]
    tickets = app_conn.execute("SELECT * FROM support.tickets WHERE contact_email = %s", [sender]).fetchall()
    assert len(tickets) == 1 and tickets[0]["channel"] == "email", "deduplicated by Message-ID"
    assert await mailbox.poll(inbox, intake, settings) == {
        "read": 0, "received": 0, "skipped": 0, "rejected": 0, "failed": 0}


async def test_mail_intake_could_not_take_stays_unread(settings):
    class Broken:
        async def receive(self, msg):
            raise ConnectionError("database is down")

    inbox = FakeInbox([("9", raw_email(message_id=f"<{uuid.uuid4()}@x>"))])
    counts = await mailbox.poll(inbox, Broken(), settings)
    assert counts["failed"] == 1 and inbox.read == []


async def test_mailpit_inbox_uses_the_api(settings):
    calls: list[tuple[str, str, bytes]] = []
    raw = raw_email()

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url), request.content))
        if request.url.path == "/api/v1/search":
            return httpx.Response(200, json={"messages": [{"ID": "abc"}]})
        if request.url.path == "/api/v1/message/abc/raw":
            return httpx.Response(200, content=raw)
        if request.url.path == "/api/v1/messages" and request.method == "PUT":
            return httpx.Response(200, text="ok")
        return httpx.Response(404)

    client = httpx.AsyncClient(base_url="http://mailpit", transport=httpx.MockTransport(handler))
    inbox = MailpitInbox(settings, client)
    assert await inbox.fetch(10) == [("abc", raw)]
    await inbox.mark_read(["abc"])
    await inbox.mark_read([])
    await inbox.aclose()
    search = httpx.URL(calls[0][1])
    assert search.params["query"] == 'is:unread to:"support@copilot.example"'
    assert calls[-1][0] == "PUT" and b'"Read":true' in calls[-1][2].replace(b" ", b"")
    assert len(calls) == 3


def test_build_inbox_follows_the_setting(settings):
    assert mailbox.build_inbox(settings) is None
    mailpit = settings.model_copy(update={"inbound_email": "mailpit"})
    assert isinstance(mailbox.build_inbox(mailpit), MailpitInbox)
    with pytest.raises(ValueError, match="IMAP_HOST"):
        mailbox.build_inbox(settings.model_copy(update={"inbound_email": "imap"}))
