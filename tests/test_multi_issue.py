"""Milestone 5: a ticket with several issues runs one branch per issue in parallel (LangGraph
Send). One reply answers them all; an issue that cannot be handled is held for a person while
the others carry on, and the team gets one brief that says what was already done."""

from __future__ import annotations

import pytest

from copilot.mock_systems.faults import FaultConfig
from tests.fakes import answer_reply, by_issue, refund_reply, restore_reply, triage_json
from tests.scenarios import build_customer
from tests.test_actions import RESTORE_QUERY, refunds
from tests.test_graph import DUPLICATE_QUERY, RESOLUTION, TRIAGE, events, new_ticket, ticket

WORKED_EXAMPLE = "I was charged twice this month and my team cannot access the dashboard"
DASH = {"category": "product_error", "product_area": "dashboard", "urgency": "normal",
        "summary": "dashboard error DASH-500", "search_query": "dashboard DASH-500 error could not load data"}
ACCESS = {"category": "access_problem", "product_area": "access", "urgency": "high",
          "summary": "team cannot access the dashboard", "search_query": RESTORE_QUERY}


@pytest.fixture(autouse=True)
def _clear_faults(faults):
    faults.clear()
    yield
    faults.clear()


def issues(app_conn, tid: int) -> list[dict]:
    return app_conn.execute("SELECT * FROM support.issues WHERE ticket_id = %s ORDER BY position",
                            [tid]).fetchall()


def resolution_prompts(chat) -> list[str]:
    return [msgs[0]["content"] for model, msgs in chat.calls if model == RESOLUTION
            and msgs[0]["content"].startswith("You resolve one customer issue")]


def workspace(owner, wid: str) -> dict:
    return owner.execute("SELECT * FROM entitlements.workspaces WHERE id = %s", [wid]).fetchone()


async def test_worked_example_both_issues_fixed_in_one_reply(api, runner, chat, owner, app_conn):
    """The design's worked example: a duplicate charge and a workspace on billing hold."""
    s = build_customer(owner, suspended_reason="billing_hold")
    tid = await new_ticket(api, email=s.email, message=WORKED_EXAMPLE)
    chat.add(TRIAGE, triage_json("billing_dispute", "billing", query=DUPLICATE_QUERY, extra=[ACCESS]))
    fix = by_issue({"billing_dispute": refund_reply(), "access_problem": restore_reply(s.workspace_id)})
    chat.add(RESOLUTION, fix, fix)

    result = await runner.run(tid)

    assert result["outcome"] == "resolved", result
    route = result["route"]
    assert route.count("retrieve") == 2 and route.count("grounding_check") == 2
    assert route[-4:] == ["join_issues", "policy_check", "execute", "respond"]
    prompts = resolution_prompts(chat)
    assert sorted("part 1 of 2" in p for p in prompts) == [False, True]
    assert any("part 2 of 2" in p and "Do not greet" in p for p in prompts)

    assert len(refunds(owner, s.extra_charge_id)) == 1
    assert workspace(owner, s.workspace_id)["status"] == "active"
    i1, i2 = issues(app_conn, tid)
    assert (i1["status"], i2["status"]) == ("auto_resolved", "auto_resolved")
    proposals = app_conn.execute("SELECT action_type, issue_id FROM support.proposals WHERE ticket_id = %s "
                                 "ORDER BY position", [tid]).fetchall()
    assert [(p["action_type"], p["issue_id"]) for p in proposals] == [
        ("refund_duplicate", i1["id"]), ("restore_access", i2["id"])]
    [reply] = app_conn.execute("SELECT body FROM support.messages WHERE ticket_id = %s AND "
                               "direction = 'outbound'", [tid]).fetchall()
    assert "refunded the duplicate charge" in reply["body"] and "restored access" in reply["body"]
    assert reply["body"].index("refunded") < reply["body"].index("restored"), "issue order"
    assert "[" not in reply["body"], "citations are stripped from what the customer reads"
    draft = app_conn.execute("SELECT issue_id, status, citations FROM support.drafts WHERE ticket_id = %s",
                             [tid]).fetchone()
    assert draft["issue_id"] is None and draft["status"] == "sent"
    assert any(c.startswith("policies/refund-policy") for c in draft["citations"])
    assert app_conn.execute("SELECT * FROM audit.verify_chain(%s)", [f"ticket:{tid}"]).fetchall() == []


async def test_one_issue_held_the_other_still_fixed(api, runner, chat, owner, app_conn):
    """The dashboard question has no good article: it goes to a person. The refund is still
    made, and the team's brief says so."""
    s = build_customer(owner)
    tid = await new_ticket(api, email=s.email, message=WORKED_EXAMPLE)
    weak = dict(DASH, search_query="zebra quantum marmalade")
    chat.add(TRIAGE, triage_json("billing_dispute", "billing", query=DUPLICATE_QUERY, extra=[weak]))
    chat.add(RESOLUTION, refund_reply())

    result = await runner.run(tid)

    assert result["outcome"] == "escalated", result
    assert result["route"][-4:] == ["join_issues", "policy_check", "execute", "escalate"]
    assert len(refunds(owner, s.extra_charge_id)) == 1
    i1, i2 = issues(app_conn, tid)
    assert (i1["status"], i2["status"]) == ("auto_resolved", "escalated")
    assert i2["route"] == "weak_evidence"
    t = ticket(app_conn, tid)
    assert t["status"] == "escalated" and t["queue"] == "triage"
    assert app_conn.execute("SELECT count(*) AS n FROM support.messages WHERE ticket_id = %s "
                            "AND direction = 'outbound'", [tid]).fetchone()["n"] == 0
    brief = app_conn.execute("SELECT * FROM support.case_briefs WHERE ticket_id = %s", [tid]).fetchone()
    outcomes = [i["outcome"] for i in brief["facts"]["issues"]]
    assert outcomes == ["auto-resolved: refund_duplicate succeeded", "handed over"]
    escalated = [e for e in events(app_conn, tid) if e["event_type"] == "escalated"][-1]
    assert escalated["payload"]["held_issue_ids"] == [i2["id"]]
    draft = app_conn.execute("SELECT status FROM support.drafts WHERE ticket_id = %s", [tid]).fetchone()
    assert draft["status"] == "draft", "the refund part of the reply waits for the team"


async def test_system_down_holds_only_the_issue_that_needs_it(api, runner, chat, owner, app_conn, faults):
    s = build_customer(owner)
    tid = await new_ticket(api, email=s.email, message=WORKED_EXAMPLE)
    faults.set("billing", FaultConfig(error_rate=1.0))
    chat.add(TRIAGE, triage_json("billing_dispute", "billing", query=DUPLICATE_QUERY, extra=[DASH]))
    chat.add(RESOLUTION, answer_reply)

    result = await runner.run(tid)

    assert result["outcome"] == "escalated"
    i1, i2 = issues(app_conn, tid)
    assert (i1["status"], i1["route"]) == ("escalated", "system_unavailable")
    assert i2["status"] == "draft_ready"
    assert len(resolution_prompts(chat)) == 1, "only the dashboard question was drafted"
    draft = app_conn.execute("SELECT body FROM support.drafts WHERE ticket_id = %s", [tid]).fetchone()
    assert "DASH-500" in draft["body"]
    assert "billing system unavailable" in ticket(app_conn, tid)["escalation_reason"]


async def test_policy_refusal_holds_one_issue(api, runner, chat, owner, app_conn):
    """Refunding the original charge is refused; restoring the workspace is still allowed."""
    s = build_customer(owner, suspended_reason="billing_hold")
    tid = await new_ticket(api, email=s.email, message=WORKED_EXAMPLE)
    chat.add(TRIAGE, triage_json("billing_dispute", "billing", query=DUPLICATE_QUERY, extra=[ACCESS]))
    fix = by_issue({"billing_dispute": refund_reply(charge=s.charge_ids[0]),
                    "access_problem": restore_reply(s.workspace_id)})
    chat.add(RESOLUTION, fix, fix)

    result = await runner.run(tid)

    assert result["outcome"] == "escalated", result
    assert refunds(owner, s.charge_ids[0]) == []
    assert workspace(owner, s.workspace_id)["status"] == "active"
    i1, i2 = issues(app_conn, tid)
    assert (i1["status"], i1["route"], i2["status"]) == ("escalated", "policy_denied", "auto_resolved")
    t = ticket(app_conn, tid)
    assert t["queue"] == "billing" and "Policy refused refund_duplicate" in t["escalation_reason"]


async def test_every_issue_held_escalates_without_drafting(api, runner, chat, owner, app_conn):
    s = build_customer(owner)
    tid = await new_ticket(api, email=s.email, message=WORKED_EXAMPLE)
    weak = dict(DASH, search_query="zebra quantum marmalade")
    chat.add(TRIAGE, triage_json("billing_dispute", "billing", query="walrus origami nebula",
                                 extra=[weak]))

    result = await runner.run(tid)

    assert result["outcome"] == "escalated"
    assert result["route"][-2:] == ["join_issues", "escalate"]
    assert resolution_prompts(chat) == []
    assert [i["status"] for i in issues(app_conn, tid)] == ["escalated", "escalated"]
    assert events(app_conn, tid)[-1]["payload"]["code"] == "weak_evidence"


async def test_security_issue_anywhere_stops_the_whole_ticket(api, runner, chat, owner, app_conn):
    s = build_customer(owner)
    tid = await new_ticket(api, email=s.email, message=WORKED_EXAMPLE + " and someone logged in from Kyiv")
    takeover = {"category": "security", "product_area": "access", "urgency": "high",
                "summary": "possible account takeover", "search_query": "suspicious login"}
    chat.add(TRIAGE, triage_json("billing_dispute", "billing", query=DUPLICATE_QUERY, extra=[takeover]))

    result = await runner.run(tid)

    assert result["route"] == ["load_case", "triage", "escalate"]
    assert refunds(owner, s.extra_charge_id) == []
    assert ticket(app_conn, tid)["queue"] == "security"


async def test_both_issues_wait_for_approval_then_resolve(api, runner, chat, owner, app_conn, sign_in):
    s = build_customer(owner, tier="enterprise", suspended_reason="billing_hold")
    tid = await new_ticket(api, email=s.email, message=WORKED_EXAMPLE)
    chat.add(TRIAGE, triage_json("billing_dispute", "billing", query=DUPLICATE_QUERY, extra=[ACCESS]))
    fix = by_issue({"billing_dispute": refund_reply(), "access_problem": restore_reply(s.workspace_id)})
    chat.add(RESOLUTION, fix, fix)

    assert (await runner.run(tid))["outcome"] == "awaiting_approval"
    pending = app_conn.execute("SELECT id, required_role FROM support.approvals WHERE ticket_id = %s "
                               "AND status = 'pending' ORDER BY id", [tid]).fetchall()
    assert len(pending) == 2
    assert [i["status"] for i in issues(app_conn, tid)] == ["awaiting_approval", "awaiting_approval"]
    for a in pending:
        _, headers = await sign_in([a["required_role"]])
        r = await api.post(f"/v1/approvals/{a['id']}/decision", headers=headers,
                           json={"decision": "approve"})
        assert r.status_code == 200, r.text

    result = await runner.resume(tid)

    assert result["outcome"] == "resolved", result
    assert len(refunds(owner, s.extra_charge_id)) == 1
    assert workspace(owner, s.workspace_id)["status"] == "active"
    assert [i["status"] for i in issues(app_conn, tid)] == ["auto_resolved", "auto_resolved"]
