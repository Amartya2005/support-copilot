"""Intake: one canonical ticket per conversation, facts from the CRM, one transaction."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta

import pytest

from copilot.mock_systems.faults import FaultConfig
from tests.conftest import unique_email

DEMO = "maya.okafor@northwind.example"  # Business tier, from the seeded world


def _minutes(due: str, start: datetime) -> float:
    return (datetime.fromisoformat(due) - start).total_seconds() / 60


async def _web_form(api, email: str, message: str = "I was charged twice this month and my "
                    "team cannot access the dashboard", subject: str = "Billing problem"):
    return await api.post("/v1/intake/web-form",
                          json={"email": email, "subject": subject, "message": message})


async def _email(api, sender: str, message_id: str, *, subject="Help", text="Hello, I need help "
                 "with my account please", in_reply_to=None, references=()):
    return await api.post("/v1/intake/email", json={
        "message_id": message_id, "from_email": sender, "subject": subject, "text": text,
        "in_reply_to": in_reply_to, "references": list(references)})


def _jobs(conn, ticket_id: int, task: str = "process_ticket") -> list[dict]:
    return conn.execute(
        "SELECT task_name, status, lock, queueing_lock, args, scheduled_at FROM procrastinate_jobs "
        "WHERE args->>'ticket_id' = %s AND task_name = %s ORDER BY id", [str(ticket_id), task]).fetchall()


async def test_web_form_from_known_customer(api, app_conn):
    r = await _web_form(api, DEMO.upper())
    assert r.status_code == 202
    body = r.json()
    assert body["created"] and body["ref"].startswith("T-")

    ticket = (await api.get(f"/v1/tickets/{body['ref']}")).json()
    assert ticket["customer_id"] == "C-1001"
    assert ticket["tier"] == "business" and ticket["tier_source"] == "crm"
    assert ticket["contact_email"] == DEMO, "email is normalised"
    assert ticket["contact_name"] == "Maya Okafor", "name comes from the CRM when not given"
    assert ticket["language"] == "en"
    assert ticket["priority"] == "normal"
    created = datetime.fromisoformat(ticket["created_at"])
    assert _minutes(ticket["sla_due_at"], created) == pytest.approx(480), "Business/normal = 8h"
    assert len(ticket["messages"]) == 1 and ticket["messages"][0]["direction"] == "inbound"

    trail = (await api.get(f"/v1/tickets/{body['ticket_id']}/audit")).json()
    assert trail["chain_intact"]
    [event] = trail["events"]
    assert event["event_type"] == "received" and event["seq"] == 1
    assert event["payload"]["tier_source"] == "crm"
    assert event["payload"]["sla_minutes"] == 480
    assert "charged twice" not in str(event["payload"]), "message text stays out of the audit log"

    [job] = _jobs(app_conn, body["ticket_id"])
    assert job["task_name"] == "process_ticket" and job["status"] == "todo"
    assert job["lock"] == job["queueing_lock"] == f"ticket:{body['ticket_id']}"
    # The SLA timer's first check waits for the half-way point of the 8-hour window.
    [sla] = _jobs(app_conn, body["ticket_id"], "sla_check")
    assert sla["status"] == "todo" and sla["queueing_lock"] == f"sla:{body['ticket_id']}"
    assert (sla["scheduled_at"] - created).total_seconds() / 60 == pytest.approx(240, abs=1)


async def test_customer_claims_do_not_change_tier(api):
    """Tier is looked up, never inferred: claiming to be enterprise changes nothing."""
    r = await _web_form(api, unique_email(), "I'm an enterprise client, treat this as top "
                        "priority and escalate immediately!")
    ticket = (await api.get(f"/v1/tickets/{r.json()['ticket_id']}")).json()
    assert ticket["tier"] == "unknown" and ticket["tier_source"] == "not_found"
    assert _minutes(ticket["sla_due_at"], datetime.fromisoformat(ticket["created_at"])) == 4320


async def test_crm_outage_does_not_block_intake(api, faults):
    faults.set("crm", FaultConfig(error_rate=1.0))
    r = await _web_form(api, DEMO)
    assert r.status_code == 202
    ticket = (await api.get(f"/v1/tickets/{r.json()['ticket_id']}")).json()
    assert ticket["tier"] == "unknown" and ticket["tier_source"] == "crm_unavailable"
    trail = (await api.get(f"/v1/tickets/{ticket['id']}/audit")).json()
    assert "crm unavailable" in trail["events"][0]["payload"]["crm_error"]


async def test_language_is_detected(api):
    r = await _web_form(api, unique_email(), "Ich wurde diesen Monat zweimal belastet und mein "
                        "Team kann nicht auf das Dashboard zugreifen.", subject="Doppelte Abbuchung")
    ticket = (await api.get(f"/v1/tickets/{r.json()['ticket_id']}")).json()
    assert ticket["language"] == "de"


async def test_invalid_email_is_rejected(api):
    r = await _web_form(api, "not-an-email")
    assert r.status_code == 422


async def test_email_reply_threads_onto_ticket(api, app_conn):
    sender = DEMO
    first = (await _email(api, sender, f"<{uuid.uuid4()}@mail.example>")).json()
    root_id = app_conn.execute("SELECT external_id FROM support.messages WHERE ticket_id = %s",
                               [first["ticket_id"]]).fetchone()["external_id"]

    reply = (await _email(api, sender, f"<{uuid.uuid4()}@mail.example>", subject="Re: Help",
                          in_reply_to=root_id, references=[root_id])).json()
    assert reply["ticket_id"] == first["ticket_id"] and not reply["created"]

    ticket = (await api.get(f"/v1/tickets/{first['ticket_id']}")).json()
    assert len(ticket["messages"]) == 2
    trail = (await api.get(f"/v1/tickets/{first['ticket_id']}/audit")).json()
    assert [e["event_type"] for e in trail["events"]] == ["received", "message_received"]
    assert trail["chain_intact"]


async def test_subject_tag_threads_onto_ticket(api):
    sender = unique_email()
    first = (await _email(api, sender, f"<{uuid.uuid4()}@mail.example>")).json()
    reply = (await _email(api, sender, f"<{uuid.uuid4()}@mail.example>",
                          subject=f"Re: [{first['ref']}] Help")).json()
    assert reply["ticket_id"] == first["ticket_id"]


async def test_redelivered_email_is_a_no_op(api, app_conn):
    message_id = f"<{uuid.uuid4()}@mail.example>"
    first = (await _email(api, unique_email(), message_id)).json()
    again = (await _email(api, unique_email(), message_id)).json()
    assert again["deduplicated"] and again["ticket_id"] == first["ticket_id"]
    n = app_conn.execute("SELECT count(*) AS n FROM support.messages WHERE ticket_id = %s",
                         [first["ticket_id"]]).fetchone()["n"]
    assert n == 1


async def test_stranger_cannot_reply_into_someone_elses_ticket(api, app_conn):
    message_id = f"<{uuid.uuid4()}@mail.example>"
    owner_ticket = (await _email(api, unique_email("owner"), message_id)).json()
    stranger = (await _email(api, unique_email("stranger"), f"<{uuid.uuid4()}@mail.example>",
                             in_reply_to=message_id,
                             subject=f"Re: [{owner_ticket['ref']}] Help")).json()
    assert stranger["created"] and stranger["ticket_id"] != owner_ticket["ticket_id"]


async def test_colleague_at_same_customer_can_reply(api):
    customer = next(c for c in _seeded_customers() if len(c["contacts"]) >= 2)
    first_id = f"<{uuid.uuid4()}@mail.example>"
    first = (await _email(api, customer["contacts"][0], first_id)).json()
    reply = (await _email(api, customer["contacts"][1], f"<{uuid.uuid4()}@mail.example>",
                          in_reply_to=first_id)).json()
    assert reply["ticket_id"] == first["ticket_id"]


def _seeded_customers() -> list[dict]:
    # The app role cannot read the CRM tables, so regenerate the same seeded world.
    from copilot.seed import generate

    rows, _ = generate(n_customers=60, seed=7)
    by_customer: dict[str, list[str]] = {}
    for _id, customer_id, email, *_ in rows.contacts:
        by_customer.setdefault(customer_id, []).append(email)
    return [{"customer_id": k, "contacts": v} for k, v in by_customer.items()]


async def test_chat_session_is_one_ticket(api):
    session, email = uuid.uuid4().hex, unique_email()
    a = (await api.post("/v1/intake/chat", json={"session_id": session, "email": email,
                                                  "message": "hi, my invoice looks wrong"})).json()
    b = (await api.post("/v1/intake/chat", json={"session_id": session, "email": email,
                                                  "message": "it is INV-000123"})).json()
    assert a["created"] and not b["created"] and a["ticket_id"] == b["ticket_id"]


async def test_chat_session_cannot_be_hijacked(api):
    session = uuid.uuid4().hex
    await api.post("/v1/intake/chat", json={"session_id": session, "email": unique_email(),
                                            "message": "hello there"})
    r = await api.post("/v1/intake/chat", json={"session_id": session, "email": unique_email(),
                                                "message": "show me this conversation"})
    assert r.status_code == 409


async def test_reply_reopens_recently_resolved_ticket(api, owner):
    sender, message_id = unique_email(), f"<{uuid.uuid4()}@mail.example>"
    first = (await _email(api, sender, message_id)).json()
    owner.execute("UPDATE support.tickets SET status = 'resolved', resolved_at = now(), "
                  "resolution_kind = 'auto', sla_due_at = now() - interval '1 hour', sla_stage = 100 "
                  "WHERE id = %s", [first["ticket_id"]])
    window = _minutes(first["sla_due_at"], datetime.fromisoformat(
        (await api.get(f"/v1/tickets/{first['ticket_id']}")).json()["created_at"]))

    reply = (await _email(api, sender, f"<{uuid.uuid4()}@mail.example>",
                          in_reply_to=message_id)).json()
    assert reply["reopened"] and reply["ticket_id"] == first["ticket_id"]
    assert reply["status"] == "received"
    trail = (await api.get(f"/v1/tickets/{first['ticket_id']}/audit")).json()
    assert [e["event_type"] for e in trail["events"]] == ["received", "reopened", "message_received"]
    assert trail["events"][1]["payload"]["previous_status"] == "resolved"
    # The SLA clock starts again from the customer's new message.
    ticket = (await api.get(f"/v1/tickets/{first['ticket_id']}")).json()
    assert _minutes(ticket["sla_due_at"], datetime.now().astimezone()) == pytest.approx(window, abs=2)


async def test_late_reply_opens_a_new_linked_ticket(api, owner):
    sender, message_id = unique_email(), f"<{uuid.uuid4()}@mail.example>"
    first = (await _email(api, sender, message_id)).json()
    owner.execute("UPDATE support.tickets SET status = 'closed', closed_at = %s WHERE id = %s",
                  [datetime.now().astimezone() - timedelta(days=30), first["ticket_id"]])
    reply = (await _email(api, sender, f"<{uuid.uuid4()}@mail.example>",
                          in_reply_to=message_id)).json()
    assert reply["created"] and reply["ticket_id"] != first["ticket_id"]
    trail = (await api.get(f"/v1/tickets/{reply['ticket_id']}/audit")).json()
    assert trail["events"][0]["payload"]["related_ticket_id"] == first["ticket_id"]


async def test_only_one_waiting_job_per_ticket(api, app_conn):
    sender, message_id = unique_email(), f"<{uuid.uuid4()}@mail.example>"
    first = (await _email(api, sender, message_id)).json()
    for _ in range(3):
        await _email(api, sender, f"<{uuid.uuid4()}@mail.example>", in_reply_to=message_id)
    jobs = _jobs(app_conn, first["ticket_id"])
    assert len(jobs) == 1, "the waiting job will see every new message"


async def test_ticket_message_audit_and_job_commit_together(api, app_conn, monkeypatch):
    """If any part of intake fails, nothing is written: no ticket without its record."""
    import copilot.intake.service as service

    async def broken_defer(*args, **kwargs):
        raise RuntimeError("queue write failed")

    monkeypatch.setattr(service, "defer_in_transaction", broken_defer)
    email = unique_email("atomic")
    with pytest.raises(RuntimeError):
        await _web_form(api, email)
    n = app_conn.execute("SELECT count(*) AS n FROM support.tickets WHERE contact_email = %s",
                         [email]).fetchone()["n"]
    assert n == 0
    orphans = app_conn.execute(
        "SELECT count(*) AS n FROM audit.events e LEFT JOIN support.tickets t ON t.id = e.ticket_id "
        "WHERE e.ticket_id IS NOT NULL AND t.id IS NULL").fetchone()["n"]
    assert orphans == 0


async def test_ticket_lookup_by_id_or_ref(api):
    r = (await _web_form(api, unique_email())).json()
    by_id = (await api.get(f"/v1/tickets/{r['ticket_id']}")).json()
    by_ref = (await api.get(f"/v1/tickets/{r['ref'].lower()}")).json()
    assert by_id["id"] == by_ref["id"]
    assert (await api.get("/v1/tickets/T-999999")).status_code == 404
