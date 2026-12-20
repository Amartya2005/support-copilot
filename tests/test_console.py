"""The manager console's API (milestone 6): metrics, the live queue, its event stream and the
ticket detail. The test database is shared by the whole session, so metrics are checked per
ticket in the views, and the endpoint's totals only for what this test adds."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime

import pytest

from copilot.api.console import Broadcaster, event_stream, sse
from tests.fakes import duplicate_charge_reply, refund_reply, triage_json
from tests.scenarios import build_customer
from tests.test_delivery import email_in, outbound_messages
from tests.test_graph import DUPLICATE_QUERY, DUPLICATE_TEXT, RESOLUTION, TRIAGE, new_ticket


@pytest.fixture(autouse=True)
def _clear_faults(faults):
    faults.clear()
    yield
    faults.clear()


def facts(app_conn, tid: int) -> dict:
    return app_conn.execute("SELECT * FROM metrics.ticket_facts WHERE ticket_id = %s", [tid]).fetchone()


async def auto_resolved(api, runner, chat, owner) -> tuple[int, object]:
    s = build_customer(owner, tier="business", amount_cents=20000)
    tid = await new_ticket(api, email=s.email, message=DUPLICATE_TEXT)
    chat.add(TRIAGE, triage_json("billing_dispute", "billing", query=DUPLICATE_QUERY))
    chat.add(RESOLUTION, refund_reply())
    assert (await runner.run(tid))["outcome"] == "resolved"
    return tid, s


async def metrics(api, headers) -> dict:
    today = datetime.now(UTC).date().isoformat()
    r = await api.get("/v1/metrics", params={"start": today, "end": today}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


async def test_metrics_are_for_managers_and_leads(api, sign_in):
    assert (await api.get("/v1/metrics")).status_code == 403   # the fixture's agent
    for role in ("manager", "support_lead"):
        _, headers = await sign_in([role])
        assert (await api.get("/v1/metrics", headers=headers)).status_code == 200
    _, headers = await sign_in(["manager"])
    r = await api.get("/v1/metrics", params={"start": "2026-02-01", "end": "2026-01-01"}, headers=headers)
    assert r.status_code == 422


async def test_auto_resolution_counts_and_its_reopen(api, runner, chat, owner, app_conn, sign_in):
    _, headers = await sign_in(["manager"])
    before = await metrics(api, headers)
    tid, s = await auto_resolved(api, runner, chat, owner)

    f = facts(app_conn, tid)
    assert f["finished"] and f["auto_resolved"] and not f["human_touched"] and not f["escalated"]
    assert f["category"] == "billing_dispute" and f["tier"] == "business"
    assert f["handling_seconds"] >= 0 and f["model_calls"] == 2 and f["api_cost_usd"] > 0

    after = await metrics(api, headers)
    assert after["finished"] == before["finished"] + 1
    assert after["auto_resolved"] == before["auto_resolved"] + 1
    assert after["auto_resolutions"] == before["auto_resolutions"] + 1
    assert any(h["path"] == "auto" for h in after["handling_time"])
    assert after["unauthorised_actions"] == {"in_window": 0, "all_time": 0}
    assert after["first_drafts"] >= before["first_drafts"] + 1
    assert after["cost"]["per_resolved_api_equivalent_usd"] > 0
    nodes = {st["node"] for st in after["stage_time"]}
    assert {"triage", "retrieve", "resolve", "execute", "respond"} <= nodes
    [day] = after["by_day"]
    assert day["key"] == datetime.now(UTC).date().isoformat() and day["tickets"] >= 1
    assert any(c["key"] == "billing_dispute" for c in after["by_category"])
    assert any(t["key"] == "business" for t in after["by_tier"])

    # The customer writes back the next day: the auto-resolution counts as reopened.
    [reply] = outbound_messages(app_conn, tid)
    assert (await email_in(api, s.email, "Still charged twice", in_reply_to=reply["external_id"]))["reopened"]
    [row] = app_conn.execute("SELECT * FROM metrics.auto_resolutions WHERE ticket_id = %s", [tid]).fetchall()
    assert row["reopened_within_7d"] and not row["window_closed"]
    reopened = await metrics(api, headers)
    assert reopened["reopen_rate_7d"] is not None and reopened["reopen_rate_7d"] > 0
    assert not facts(app_conn, tid)["finished"], "reopened: no longer counted as finished"


async def test_escalation_and_approval_metrics(api, runner, chat, owner, app_conn, sign_in):
    # A security ticket goes straight to a person.
    tid = await new_ticket(api, message="Someone logged into our admin account from abroad, "
                                        "I think we were hacked", subject="Hacked")
    chat.add(TRIAGE, triage_json("security", "access", urgency="high"))
    assert (await runner.run(tid))["outcome"] == "escalated"
    f = facts(app_conn, tid)
    assert f["escalated"] and not f["finished"] and f["seconds_to_escalation"] >= 0
    [code] = app_conn.execute("SELECT code FROM metrics.exceptions WHERE ticket_id = %s", [tid]).fetchall()

    # An enterprise refund waits for a billing approver.
    s = build_customer(owner, tier="enterprise")
    rid = await new_ticket(api, email=s.email, message=DUPLICATE_TEXT)
    chat.add(TRIAGE, triage_json("billing_dispute", "billing", query=DUPLICATE_QUERY))
    chat.add(RESOLUTION, refund_reply())
    assert (await runner.run(rid))["outcome"] == "awaiting_approval"
    [a] = app_conn.execute("SELECT * FROM metrics.approval_waits WHERE ticket_id = %s", [rid]).fetchall()
    assert a["required_role"] == "billing_approver" and not a["decided"]

    _, approver = await sign_in(["billing_approver"])
    r = await api.post(f"/v1/approvals/{a['approval_id']}/decision", headers=approver,
                       json={"decision": "approve"})
    assert r.status_code == 200, r.text
    assert (await runner.resume(rid))["outcome"] == "resolved"
    assert not facts(app_conn, rid)["auto_resolved"], "an approval is a person's action"
    assert not app_conn.execute("SELECT 1 FROM metrics.auto_resolutions WHERE ticket_id = %s",
                                [rid]).fetchall(), "nor does it count towards the reopen rate"
    assert facts(app_conn, rid)["finished"]

    _, headers = await sign_in(["manager"])
    m = await metrics(api, headers)
    assert any(e["code"] == code["code"] for e in m["exceptions"])
    [billing] = [w for w in m["approval_wait"] if w["role"] == "billing_approver"]
    assert billing["decided"] >= 1 and billing["p50_seconds"] is not None
    assert m["time_to_escalation"]["p50_seconds"] is not None
    assert any(h["path"] == "assisted" for h in m["handling_time"])


async def test_first_grounding_pass_counts_the_first_draft_only(api, runner, chat, app_conn):
    from tests.fakes import invented_amount_reply

    tid = await new_ticket(api)
    chat.add(TRIAGE, triage_json("billing_dispute", "billing", query=DUPLICATE_QUERY))
    chat.add(RESOLUTION, invented_amount_reply, duplicate_charge_reply)
    assert (await runner.run(tid))["outcome"] == "draft_ready"
    [first] = app_conn.execute("SELECT passed FROM metrics.first_grounding WHERE ticket_id = %s",
                               [tid]).fetchall()
    assert first["passed"] is False, "the redraft passed, but the first draft did not"


async def test_live_queue_lists_open_tickets_by_sla(api, runner, chat, app_conn):
    tid = await new_ticket(api)
    r = await api.get("/v1/queue")
    assert r.status_code == 200, r.text
    body = r.json()
    mine = [t for t in body["tickets"] if t["id"] == tid]
    assert mine and mine[0]["status"] == "received" and mine[0]["sla_due_at"]
    assert body["counts"]["received"] >= 1 and body["server_time"]
    dues = [t["sla_due_at"] for t in body["tickets"]]
    assert dues == sorted(dues)
    assert all(t["status"] not in ("resolved", "closed") for t in body["tickets"])
    assert (await api.get("/v1/queue", headers={"authorization": ""})).status_code == 401


async def test_ticket_detail_has_runs_evidence_proposals_and_cost(api, runner, chat, owner):
    tid, _ = await auto_resolved(api, runner, chat, owner)
    d = (await api.get(f"/v1/tickets/{tid}")).json()
    [run] = d["runs"]
    assert run["status"] == "completed" and run["outcome"] == "resolved"
    [issue] = d["issues"]
    assert issue["category"] == "billing_dispute" and issue["evidence"]
    assert issue["evidence"][0]["rank"] == 1 and issue["evidence"][0]["title"]
    [p] = d["proposals"]
    assert p["action_type"] == "refund_duplicate" and p["policy_outcome"] == "allow"
    assert p["action_status"] == "succeeded"
    assert d["cost"]["model_calls"] == 2 and d["cost"]["input_tokens"] > 0


async def test_changes_are_announced_to_listeners(settings, app_conn):
    broadcaster = Broadcaster(settings.database_url)
    queue = broadcaster.subscribe()
    try:
        # The listener connects in the background; keep poking until it hears.
        tid = app_conn.execute("SELECT id FROM support.tickets ORDER BY id LIMIT 1").fetchone()["id"]
        event = None
        for _ in range(50):
            app_conn.execute("UPDATE support.tickets SET priority = priority WHERE id = %s", [tid])
            app_conn.execute("UPDATE support.tickets SET owner = owner WHERE id = %s", [tid])
            try:
                event = await asyncio.wait_for(queue.get(), timeout=0.1)
                break
            except TimeoutError:
                continue
        assert event == {"kind": "ticket", "id": tid, "ticket_id": tid}
    finally:
        broadcaster.unsubscribe(queue)
        await broadcaster.aclose()


async def test_a_slow_reader_is_told_to_reload():
    b = Broadcaster("postgresql://unused")
    q: asyncio.Queue = asyncio.Queue(2)
    b._subscribers.add(q)
    for i in range(3):
        b.publish({"kind": "ticket", "id": i})
    assert q.get_nowait() == {"kind": "reload"} and q.empty()


async def test_event_stream_format():
    class Request:
        async def is_disconnected(self) -> bool:
            return True

    q: asyncio.Queue = asyncio.Queue()
    q.put_nowait({"kind": "approval", "id": 7, "ticket_id": 3})
    chunks = [c async for c in event_stream(Request(), q, heartbeat=0.01)]
    assert chunks[0].startswith("event: ready\n")
    assert chunks[1] == sse("approval", {"kind": "approval", "id": 7, "ticket_id": 3})
    assert json.loads(chunks[1].split("data: ")[1]) == {"kind": "approval", "id": 7, "ticket_id": 3}
    assert len(chunks) == 2, "a closed connection ends the stream at the next heartbeat"
