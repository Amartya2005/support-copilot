"""Milestone 5: replies reach the customer. Email goes out through SMTP (a fake relay here)
threaded onto the customer's message; chat replies are read by the widget with the token
intake issued; a reply that cannot be delivered hands the ticket to a person."""

from __future__ import annotations

import uuid

import pytest

from copilot import outbound
from copilot.outbound import reply_subject
from tests.conftest import unique_email
from tests.fakes import FakeMailer, refund_reply, triage_json
from tests.scenarios import build_customer
from tests.test_graph import DUPLICATE_QUERY, DUPLICATE_TEXT, RESOLUTION, TRIAGE, events, ticket


@pytest.fixture(autouse=True)
def _clear_faults(faults):
    faults.clear()
    yield
    faults.clear()


async def email_in(api, sender: str, text: str, *, subject: str = "Charged twice",
                   message_id: str | None = None, in_reply_to: str | None = None) -> dict:
    r = await api.post("/v1/intake/email", json={
        "message_id": message_id or f"<{uuid.uuid4()}@customer.example>", "from_email": sender,
        "subject": subject, "text": text, "in_reply_to": in_reply_to,
        "references": [in_reply_to] if in_reply_to else []})
    assert r.status_code == 202, r.text
    return r.json()


def outbound_messages(app_conn, tid: int) -> list[dict]:
    return app_conn.execute("SELECT * FROM support.messages WHERE ticket_id = %s AND direction = 'outbound' "
                            "ORDER BY id", [tid]).fetchall()


def jobs(app_conn, task: str, key: str, value) -> list[dict]:
    return app_conn.execute(f"SELECT * FROM procrastinate_jobs WHERE task_name = %s AND args->>'{key}' = %s "
                            "ORDER BY id", [task, str(value)]).fetchall()


def test_reply_subject_is_one_line_and_tagged():
    assert reply_subject("Charged twice", "T-000042") == "Re: Charged twice [T-000042]"
    assert reply_subject("RE: Re: Charged twice [T-000042]", "T-000042") == "Re: Charged twice [T-000042]"
    assert reply_subject("Help\r\nBcc: victim@example.com", "T-000001") == (
        "Re: Help Bcc: victim@example.com [T-000001]"), "no header injection"
    assert reply_subject(None, "T-000001") == "Re: Your support request [T-000001]"


async def test_auto_resolved_email_is_delivered_in_the_customers_thread(
        api, runner, chat, owner, app_conn, pool, settings):
    s = build_customer(owner)
    first_id = f"<{uuid.uuid4()}@customer.example>"
    tid = (await email_in(api, s.email, DUPLICATE_TEXT, message_id=first_id))["ticket_id"]
    chat.add(TRIAGE, triage_json("billing_dispute", "billing", query=DUPLICATE_QUERY))
    chat.add(RESOLUTION, refund_reply())
    assert (await runner.run(tid))["outcome"] == "resolved"

    [msg] = outbound_messages(app_conn, tid)
    assert msg["delivery_status"] == "pending" and msg["recipient"] == s.email
    assert msg["external_id"].startswith("<") and msg["external_id"].endswith("@copilot.example>")
    [job] = jobs(app_conn, "deliver_message", "message_id", msg["id"])
    assert job["queue_name"] == settings.outbound_queue and job["status"] == "todo"

    mailer = FakeMailer()
    assert await outbound.deliver(pool, mailer, settings, msg["id"]) == "sent"
    [sent] = mailer.sent
    t = ticket(app_conn, tid)
    assert sent["Subject"] == f"Re: Charged twice [{t['ref']}]"
    assert sent["To"].endswith(f"<{s.email}>") and sent["From"].endswith(f"<{settings.support_address}>")
    assert sent["Message-ID"] == msg["external_id"]
    assert sent["In-Reply-To"] == first_id and first_id in sent["References"]
    assert "refunded the duplicate charge" in sent.get_content()

    msg = outbound_messages(app_conn, tid)[0]
    assert msg["delivery_status"] == "sent" and msg["delivered_at"] and msg["delivery_attempts"] == 1
    assert await outbound.deliver(pool, mailer, settings, msg["id"]) == "skipped", "never sent twice"
    assert len(mailer.sent) == 1
    [delivered] = [e for e in events(app_conn, tid) if e["event_type"] == "delivered"]
    assert delivered["payload"]["via"] == "email"

    # The customer answers our email: it threads onto the same ticket and reopens it.
    again = await email_in(api, s.email, "Thanks, but I still see two charges",
                           subject=sent["Subject"], in_reply_to=sent["Message-ID"])
    assert again["ticket_id"] == tid and again["reopened"]


async def test_failed_send_is_retried_then_handed_to_a_person(api, app_conn, pool, settings):
    tid = (await email_in(api, unique_email(), "How do I export my invoices?"))["ticket_id"]
    r = await api.post(f"/v1/tickets/{tid}/reply", json={"body": "Go to Billing > Invoices.",
                                                         "resolve": True})
    assert r.status_code == 202, r.text
    mid = r.json()["message_id"]

    mailer = FakeMailer()
    mailer.fail = 1
    with pytest.raises(ConnectionRefusedError):
        await outbound.deliver(pool, mailer, settings, mid)
    [msg] = outbound_messages(app_conn, tid)
    assert msg["delivery_status"] == "pending" and msg["delivery_attempts"] == 1
    assert "refused" in msg["delivery_error"]

    # The worker gives up after its last attempt.
    await outbound.give_up(pool, mid, "ConnectionRefusedError: SMTP relay refused the connection")
    [msg] = outbound_messages(app_conn, tid)
    assert msg["delivery_status"] == "failed"
    t = ticket(app_conn, tid)
    assert t["status"] == "escalated" and t["queue"] == "triage" and t["resolved_at"] is None
    assert "could not be delivered" in t["escalation_reason"]
    follow_ups = app_conn.execute("SELECT status FROM support.follow_ups WHERE ticket_id = %s",
                                  [tid]).fetchall()
    assert [f["status"] for f in follow_ups] == ["cancelled"], "a ticket whose reply never arrived stays open"
    kinds = [e["event_type"] for e in events(app_conn, tid)]
    assert kinds[-2:] == ["delivery_failed", "escalated"]
    assert app_conn.execute("SELECT * FROM audit.verify_chain(%s)", [f"ticket:{tid}"]).fetchall() == []


async def test_chat_replies_are_read_with_the_session_token(api, app_conn, pool, settings):
    session = uuid.uuid4().hex
    r = await api.post("/v1/intake/chat", json={"session_id": session, "email": unique_email(),
                                                "message": "Where do I change my plan?"})
    out = r.json()
    token = out["chat_token"]
    assert token and len(token) == 64

    url = f"/v1/intake/chat/{session}/messages"
    assert (await api.get(url, headers={"authorization": ""})).status_code == 403
    assert (await api.get(url, headers={"x-chat-token": "0" * 64})).status_code == 403
    other = uuid.uuid4().hex
    stranger = await api.get(f"/v1/intake/chat/{other}/messages", headers={"x-chat-token": token})
    assert stranger.status_code == 403, "a token opens its own session only"

    reply = await api.post(f"/v1/tickets/{out['ticket_id']}/reply",
                           json={"body": "Settings > Plan lets you change it.", "resolve": True})
    mid = reply.json()["message_id"]
    seen = (await api.get(url, headers={"x-chat-token": token, "authorization": ""})).json()
    assert [m["direction"] for m in seen] == ["inbound"], "a reply shows once it is delivered"

    mailer = FakeMailer()
    assert await outbound.deliver(pool, mailer, settings, mid) == "sent"
    assert mailer.sent == [], "chat is not emailed"
    seen = (await api.get(url, headers={"x-chat-token": token, "authorization": ""})).json()
    assert [(m["direction"], m["author"]) for m in seen][-1] == ("outbound", "support")
    assert seen[-1]["body"] == "Settings > Plan lets you change it."
    newer = (await api.get(url, params={"after": seen[0]["id"]},
                           headers={"x-chat-token": token, "authorization": ""})).json()
    assert [m["id"] for m in newer] == [mid]
    msg = app_conn.execute("SELECT external_id, subject FROM support.messages WHERE id = %s",
                           [mid]).fetchone()
    assert msg == {"external_id": None, "subject": None}


async def test_person_asking_a_question_waits_for_the_customer(api, app_conn, owner):
    tid = (await email_in(api, unique_email(), "Can you change the invoice address?"))["ticket_id"]
    owner.execute("UPDATE support.tickets SET sla_due_at = now() - interval '1 hour', sla_stage = 100 "
                  "WHERE id = %s", [tid])
    r = await api.post(f"/v1/tickets/{tid}/reply", json={"body": "Which address should it show?"})
    assert r.json()["status"] == "awaiting_customer"
    t = ticket(app_conn, tid)
    assert t["status"] == "awaiting_customer" and t["owner"].startswith("staff.")
    sent = outbound_messages(app_conn, tid)[0]

    answer = await email_in(api, t["contact_email"], "Use 1 Main St, Springfield.",
                            subject=sent["subject"], in_reply_to=sent["external_id"])
    assert answer["ticket_id"] == tid and answer["status"] == "received" and not answer["reopened"]
    t = ticket(app_conn, tid)
    assert t["status"] == "received" and t["sla_stage"] == 0 and t["sla_due_at"] > t["sla_started_at"]
    assert t["sla_started_at"] > t["created_at"], "the clock restarts at the customer's answer"


async def test_reply_rejects_a_closed_ticket_and_someone_elses_draft(api, owner):
    tid = (await email_in(api, unique_email(), "Question about invoices"))["ticket_id"]
    r = await api.post(f"/v1/tickets/{tid}/reply", json={"body": "Hello", "draft_id": 999999999})
    assert r.status_code == 409
    owner.execute("UPDATE support.tickets SET status = 'closed' WHERE id = %s", [tid])
    assert (await api.post(f"/v1/tickets/{tid}/reply", json={"body": "Hello"})).status_code == 409
    anonymous = await api.post(f"/v1/tickets/{tid}/reply", json={"body": "Hello"},
                               headers={"authorization": ""})
    assert anonymous.status_code == 401
