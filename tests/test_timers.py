"""Milestone 5: SLA timers and follow-ups, as deferred jobs. Warnings at 50% and 80% of the
SLA window, a breach at 100% that raises the priority and hands the ticket to the next tier;
follow-ups that close a quiet ticket and check that restored access stayed restored."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from copilot import outbound, timers
from tests.conftest import unique_email
from tests.fakes import FakeMailer, restore_reply, triage_json
from tests.scenarios import build_customer
from tests.test_actions import RESTORE_QUERY, RESTORE_TEXT
from tests.test_graph import DUPLICATE_QUERY, RESOLUTION, TRIAGE, events, new_ticket, ticket


@pytest.fixture(autouse=True)
def _clear_faults(faults):
    faults.clear()
    yield
    faults.clear()


def at(t: dict, fraction: float) -> datetime:
    return t["sla_started_at"] + (t["sla_due_at"] - t["sla_started_at"]) * fraction


def sla_jobs(app_conn, tid: int) -> list[dict]:
    return app_conn.execute("SELECT * FROM procrastinate_jobs WHERE task_name = 'sla_check' AND "
                            "args->>'ticket_id' = %s AND status = 'todo'", [str(tid)]).fetchall()


def follow_ups(app_conn, tid: int) -> list[dict]:
    return app_conn.execute("SELECT * FROM support.follow_ups WHERE ticket_id = %s ORDER BY id",
                            [tid]).fetchall()


async def test_warnings_at_half_and_four_fifths_then_a_breach(api, app_conn, pool, settings):
    tid = await new_ticket(api, email=unique_email())
    t = ticket(app_conn, tid)
    assert t["sla_stage"] == 0 and t["priority"] == "normal"

    assert (await timers.sla_check(pool, settings, tid, now=at(t, 0.3)))["stages"] == [], "too early"
    r = await timers.sla_check(pool, settings, tid, now=at(t, 0.55))
    assert r == {"ticket_id": tid, "stages": [50], "next": 80}
    [job] = sla_jobs(app_conn, tid)
    assert abs((job["scheduled_at"] - at(t, 0.8)).total_seconds()) < 1, "planned for the next stage"
    assert (await timers.sla_check(pool, settings, tid, now=at(t, 0.6)))["stages"] == [], "nothing twice"

    r = await timers.sla_check(pool, settings, tid, now=at(t, 0.81))
    assert r["stages"] == [80]
    r = await timers.sla_check(pool, settings, tid, now=at(t, 1.01))
    assert r["stages"] == [100] and r["next"] is None
    assert sla_jobs(app_conn, tid) == [], "no check after the breach"

    t = ticket(app_conn, tid)
    assert t["sla_stage"] == 100 and t["sla_breached_at"] is not None
    assert t["priority"] == "high", "one step up"
    assert t["status"] == "escalated" and t["queue"] == settings.sla_breach_queue
    assert t["escalation_reason"].startswith("SLA breached")
    sla = [e for e in events(app_conn, tid) if e["event_type"].startswith("sla_")]
    assert [(e["event_type"], e["payload"].get("stage")) for e in sla] == [
        ("sla_warning", 50), ("sla_warning", 80), ("sla_breached", None)]
    breach = sla[-1]["payload"]
    assert breach["priority_before"] == "normal" and breach["queue_after"] == "support_lead"
    assert app_conn.execute("SELECT * FROM audit.verify_chain(%s)", [f"ticket:{tid}"]).fetchall() == []


async def test_a_late_check_records_every_stage_it_missed(api, app_conn, pool, settings):
    tid = await new_ticket(api, email=unique_email())
    t = ticket(app_conn, tid)
    assert (await timers.sla_check(pool, settings, tid, now=at(t, 2)))["stages"] == [50, 80, 100]


async def test_breach_while_waiting_for_an_approver_keeps_the_ticket_there(api, app_conn, owner, pool,
                                                                            settings):
    """The approval's own expiry hands it on; the timer only raises the priority."""
    tid = await new_ticket(api, email=unique_email())
    owner.execute("UPDATE support.tickets SET status = 'awaiting_approval', queue = 'billing_approver', "
                  "priority = 'urgent' WHERE id = %s", [tid])
    t = ticket(app_conn, tid)
    await timers.sla_check(pool, settings, tid, now=at(t, 1.1))
    t = ticket(app_conn, tid)
    assert (t["status"], t["queue"], t["priority"]) == ("awaiting_approval", "billing_approver", "urgent")
    assert t["sla_breached_at"] is not None


@pytest.mark.parametrize("status", ["resolved", "closed", "awaiting_customer"])
async def test_the_clock_stops_when_the_next_move_is_not_ours(api, app_conn, owner, pool, settings, status):
    tid = await new_ticket(api, email=unique_email())
    owner.execute("UPDATE support.tickets SET status = %s WHERE id = %s", [status, tid])
    t = ticket(app_conn, tid)
    assert (await timers.sla_check(pool, settings, tid, now=at(t, 2)))["stopped"] == status
    assert ticket(app_conn, tid)["sla_stage"] == 0


async def test_raising_the_priority_moves_the_next_check(api, runner, chat, app_conn):
    tid = await new_ticket(api, email=unique_email())
    [before] = sla_jobs(app_conn, tid)
    assert before["scheduled_at"] > datetime.now(UTC)
    chat.add(TRIAGE, triage_json("billing_dispute", "billing", urgency="critical", query=DUPLICATE_QUERY))
    await runner.run(tid)
    t = ticket(app_conn, tid)
    assert t["priority"] == "urgent"
    jobs = app_conn.execute("SELECT * FROM procrastinate_jobs WHERE task_name = 'sla_check' AND "
                            "args->>'ticket_id' = %s ORDER BY id", [str(tid)]).fetchall()
    [job] = jobs
    assert job["id"] != before["id"], "the old plan is withdrawn"
    assert job["status"] == "todo" and job["scheduled_at"] is None, "the new deadline is checked at once"


# Follow-ups ------------------------------------------------------------------------------------

async def test_quiet_ticket_is_closed_once_the_reply_is_delivered(api, app_conn, pool, adapters, settings):
    tid = await new_ticket(api, email=unique_email())
    r = await api.post(f"/v1/tickets/{tid}/reply", json={"body": "Done, see Billing > Invoices.",
                                                         "resolve": True})
    assert r.json()["status"] == "resolved"
    t = ticket(app_conn, tid)
    assert t["resolution_kind"] == "human" and t["resolved_at"]
    [f] = follow_ups(app_conn, tid)
    assert f["kind"] == "close_if_quiet" and f["status"] == "scheduled"
    hours = (f["due_at"] - f["created_at"]).total_seconds() / 3600
    assert hours == pytest.approx(settings.follow_up_quiet_hours, abs=0.01)
    [job] = app_conn.execute("SELECT * FROM procrastinate_jobs WHERE task_name = 'run_follow_up' AND "
                             "args->>'follow_up_id' = %s", [str(f["id"])]).fetchall()
    assert job["scheduled_at"] == f["due_at"]

    # The reply is still on its way: decide later.
    r = await timers.run_follow_up(pool, adapters, settings, f["id"])
    assert r["status"] == "scheduled" and ticket(app_conn, tid)["status"] == "resolved"

    await outbound.deliver(pool, FakeMailer(), settings, r_mid(app_conn, tid))
    r = await timers.run_follow_up(pool, adapters, settings, f["id"])
    assert r == {"follow_up_id": f["id"], "status": "done", "outcome": "closed: no answer from the customer"}
    t = ticket(app_conn, tid)
    assert t["status"] == "closed" and t["closed_at"]
    assert (await timers.run_follow_up(pool, adapters, settings, f["id"]))["skipped"] == "done"
    kinds = [e["event_type"] for e in events(app_conn, tid)]
    assert kinds[-3:] == ["delivered", "closed", "follow_up_done"]


def r_mid(app_conn, tid: int) -> int:
    return app_conn.execute("SELECT id FROM support.messages WHERE ticket_id = %s AND direction = 'outbound'",
                            [tid]).fetchone()["id"]


async def test_customer_answer_cancels_the_close(api, app_conn, pool, adapters, settings):
    sender = unique_email()
    tid = await new_ticket(api, email=sender, subject="Invoice address")
    await api.post(f"/v1/tickets/{tid}/reply", json={"body": "Updated.", "resolve": True})
    await outbound.deliver(pool, FakeMailer(), settings, r_mid(app_conn, tid))
    ref = ticket(app_conn, tid)["ref"]
    again = await api.post("/v1/intake/email", json={
        "message_id": "<answer-1@customer.example>", "from_email": sender,
        "subject": f"Re: Invoice address [{ref}]", "text": "It still shows the old one."})
    assert again.json()["reopened"]
    [f] = follow_ups(app_conn, tid)
    r = await timers.run_follow_up(pool, adapters, settings, f["id"])
    assert r["status"] == "cancelled" and r["outcome"] == "ticket is received"
    assert ticket(app_conn, tid)["status"] == "received"


async def test_restored_access_is_checked_again_and_reopened_if_lost(
        api, runner, chat, owner, app_conn, pool, adapters, settings):
    s = build_customer(owner, tier="starter", duplicate=False, suspended_reason="billing_hold")
    tid = await new_ticket(api, email=s.email, message=RESTORE_TEXT, subject="Locked out")
    chat.add(TRIAGE, triage_json("access_problem", "access", query=RESTORE_QUERY))
    chat.add(RESOLUTION, restore_reply(s.workspace_id))
    assert (await runner.run(tid))["outcome"] == "resolved"

    check, close = follow_ups(app_conn, tid)
    assert (check["kind"], close["kind"]) == ("confirm_access", "close_if_quiet")
    assert check["detail"] == {"workspace_id": s.workspace_id} and check["run_id"] is not None
    minutes = (check["due_at"] - check["created_at"]).total_seconds() / 60
    assert minutes == pytest.approx(settings.access_check_minutes, abs=0.1)

    # The hold comes back (say the payment bounced again).
    owner.execute("UPDATE entitlements.workspaces SET status = 'suspended', "
                  "suspended_reason = 'billing_hold' "
                  "WHERE id = %s", [s.workspace_id])
    r = await timers.run_follow_up(pool, adapters, settings, check["id"])
    assert r["status"] == "done" and "suspended again (billing_hold)" in r["outcome"]
    t = ticket(app_conn, tid)
    assert t["status"] == "escalated" and t["queue"] == "support" and t["resolved_at"] is None
    assert "Access check after the fix" in t["escalation_reason"]
    assert follow_ups(app_conn, tid)[1]["status"] == "cancelled", "a reopened ticket is not closed"
    kinds = [e["event_type"] for e in events(app_conn, tid)]
    assert kinds[-3:] == ["reopened", "escalated", "follow_up_done"]


async def test_access_still_active_is_simply_done(api, owner, app_conn, pool, adapters, settings):
    s = build_customer(owner, duplicate=False)
    tid = await new_ticket(api, email=s.email, message=RESTORE_TEXT, subject="Locked out")
    async with pool.connection() as conn, conn.transaction():
        fid = await timers.schedule_follow_up(conn, ticket_id=tid, kind="confirm_access", settings=settings,
                                              due_at=datetime.now(UTC) + timedelta(minutes=1),
                                              detail={"workspace_id": s.workspace_id})
    r = await timers.run_follow_up(pool, adapters, settings, fid)
    assert r["status"] == "done" and r["outcome"] == f"workspace {s.workspace_id} is active"
    assert ticket(app_conn, tid)["status"] == "received", "nothing else changes"


async def test_access_check_retries_while_the_system_is_down(api, owner, faults, pool, adapters, settings,
                                                             app_conn):
    from copilot.adapters import AdapterUnavailable
    from copilot.mock_systems.faults import FaultConfig

    s = build_customer(owner, duplicate=False)
    tid = await new_ticket(api, email=s.email, message=RESTORE_TEXT, subject="Locked out")
    async with pool.connection() as conn, conn.transaction():
        fid = await timers.schedule_follow_up(conn, ticket_id=tid, kind="confirm_access", settings=settings,
                                              due_at=datetime.now(UTC),
                                              detail={"workspace_id": s.workspace_id})
    faults.set("entitlements", FaultConfig(error_rate=1.0))
    with pytest.raises(AdapterUnavailable):
        await timers.run_follow_up(pool, adapters, settings, fid)
    assert follow_ups(app_conn, tid)[0]["status"] == "scheduled", "the job's retry decides it later"
