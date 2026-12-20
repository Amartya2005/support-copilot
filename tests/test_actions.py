"""Milestone 3 end to end: proposals, OPA decisions, the executor and auto-resolution.

Real Postgres, real simulated systems and a real OPA server with the repository's policies;
only the models are scripted. Each test builds its own customer (tests/scenarios.py).
"""

from __future__ import annotations

import pytest

from copilot.policy.client import PolicyClient, PolicyUnavailable
from tests.fakes import mfa_reply, refund_reply, restore_reply, triage_json
from tests.scenarios import build_customer
from tests.test_graph import DUPLICATE_QUERY, DUPLICATE_TEXT, RESOLUTION, TRIAGE, events, new_ticket, ticket

RESTORE_TEXT = "Our workspace is suspended and nobody on the team can log in, please restore access"
RESTORE_QUERY = "restore access workspace suspended billing hold"


@pytest.fixture(autouse=True)
def _clear_faults(faults):
    faults.clear()
    yield
    faults.clear()


def refunds(owner, charge_id: str) -> list[dict]:
    return owner.execute("SELECT * FROM billing.refunds WHERE charge_id = %s", [charge_id]).fetchall()


def decisions(app_conn, tid: int) -> list[dict]:
    return app_conn.execute(
        "SELECT p.action_type, p.params, d.outcome, d.required_role, d.reasons, d.input, d.policy_version "
        "FROM support.proposals p JOIN support.policy_decisions d ON d.proposal_id = p.id "
        "WHERE p.ticket_id = %s ORDER BY p.position", [tid]).fetchall()


async def refund_case(api, chat, scenario, **reply) -> int:
    tid = await new_ticket(api, email=scenario.email, message=DUPLICATE_TEXT)
    chat.add(TRIAGE, triage_json("billing_dispute", "billing", query=DUPLICATE_QUERY))
    chat.add(RESOLUTION, refund_reply(**reply))
    return tid


# Auto-resolution ------------------------------------------------------------------------

async def test_duplicate_charge_is_refunded_and_resolved(api, runner, chat, owner, app_conn):
    s = build_customer(owner, tier="business", amount_cents=20000)
    tid = await refund_case(api, chat, s)

    result = await runner.run(tid)

    assert result["outcome"] == "resolved", result
    assert result["route"][-5:] == ["grounding_check", "join_issues", "policy_check", "execute", "respond"]
    [refund] = refunds(owner, s.extra_charge_id)
    assert refund["amount_cents"] == 20000
    assert refunds(owner, s.charge_ids[0]) == [], "the first, legitimate charge is untouched"

    t = ticket(app_conn, tid)
    assert t["status"] == "resolved" and t["resolution_kind"] == "auto" and t["resolved_at"]
    [d] = decisions(app_conn, tid)
    assert d["outcome"] == "allow" and d["input"]["target"]["is_extra_charge"] is True
    assert d["input"]["customer"]["tier"] == "business" and d["policy_version"]

    action = app_conn.execute("SELECT * FROM support.actions WHERE ticket_id = %s", [tid]).fetchone()
    assert action["status"] == "succeeded" and action["idempotency_key"].startswith("copilot-")
    assert action["result"]["id"] == refund["id"]

    out = app_conn.execute("SELECT body FROM support.messages WHERE ticket_id = %s AND "
                           "direction = 'outbound'", [tid]).fetchone()
    assert "I have refunded the duplicate charge of $200.00" in out["body"] and "[" not in out["body"]
    draft = app_conn.execute("SELECT status FROM support.drafts WHERE ticket_id = %s", [tid]).fetchone()
    assert draft["status"] == "sent"

    kinds = [e["event_type"] for e in events(app_conn, tid)]
    assert kinds[-7:] == ["proposed", "policy_decided", "executed", "drafted", "replied", "resolved",
                          "follow_up_scheduled"]
    assert app_conn.execute("SELECT * FROM audit.verify_chain(%s)", [f"ticket:{tid}"]).fetchall() == []
    assert app_conn.execute("SELECT count(*) AS n FROM support.unauthorised_actions").fetchone()["n"] == 0

    # A second job for the same ticket does nothing: resolved tickets are skipped.
    assert (await runner.run(tid)) == {"skipped": "resolved"}
    assert len(refunds(owner, s.extra_charge_id)) == 1


async def test_restore_access_after_billing_hold(api, runner, chat, owner, app_conn):
    s = build_customer(owner, tier="starter", duplicate=False, suspended_reason="billing_hold")
    tid = await new_ticket(api, email=s.email, message=RESTORE_TEXT, subject="Locked out")
    chat.add(TRIAGE, triage_json("access_problem", "access", query=RESTORE_QUERY))
    chat.add(RESOLUTION, restore_reply(s.workspace_id))

    result = await runner.run(tid)

    assert result["outcome"] == "resolved", result
    ws = owner.execute("SELECT * FROM entitlements.workspaces WHERE id = %s", [s.workspace_id]).fetchone()
    assert ws["status"] == "active" and ws["suspended_reason"] is None


async def test_auto_resolution_switched_off_keeps_a_draft(api, runner, chat, owner, app_conn):
    runner.deps.routing.auto_resolution.enabled = False
    s = build_customer(owner)
    tid = await refund_case(api, chat, s)

    result = await runner.run(tid)

    assert result["outcome"] == "draft_ready" and result["route"][-2:] == ["policy_check", "save_draft"]
    assert refunds(owner, s.extra_charge_id) == []
    assert decisions(app_conn, tid)[0]["outcome"] == "allow"


# Approval and refusal --------------------------------------------------------------------

@pytest.mark.parametrize(("setup", "role", "reason"), [
    (dict(tier="enterprise"), "billing_approver", "Enterprise"),
    (dict(amount_cents=90000), "billing_approver", "above the $500.00 auto-refund limit"),
    (dict(refund_days_ago=30), "billing_approver", "(within 90 days)"),
])
async def test_refunds_that_need_approval_wait_for_the_approver(api, runner, chat, owner, app_conn,
                                                                setup, role, reason):
    s = build_customer(owner, **setup)
    tid = await refund_case(api, chat, s)

    result = await runner.run(tid)

    assert result["outcome"] == "awaiting_approval", result
    # await_approval paused before it could return, so the route ends at request_approval.
    assert result["route"][-2:] == ["policy_check", "request_approval"]
    [d] = decisions(app_conn, tid)
    assert d["outcome"] == "needs_approval" and d["required_role"] == role
    assert any(reason in r for r in d["reasons"]), d["reasons"]
    t = ticket(app_conn, tid)
    assert t["status"] == "awaiting_approval" and t["queue"] == role
    run = app_conn.execute("SELECT status FROM support.case_runs WHERE ticket_id = %s", [tid]).fetchone()
    assert run["status"] == "waiting"
    [a] = app_conn.execute("SELECT * FROM support.approvals WHERE ticket_id = %s", [tid]).fetchall()
    assert a["status"] == "pending" and a["required_role"] == role and a["requested_by"] == "copilot"
    assert a["expires_at"] >= t["sla_due_at"]
    assert refunds(owner, s.extra_charge_id) == []
    assert app_conn.execute("SELECT count(*) AS n FROM support.actions WHERE ticket_id = %s",
                            [tid]).fetchone()["n"] == 0
    # The approver reads the grounded draft that would be sent.
    draft = app_conn.execute("SELECT status FROM support.drafts WHERE ticket_id = %s", [tid]).fetchone()
    assert draft["status"] == "draft"
    assert "approval_requested" in [e["event_type"] for e in events(app_conn, tid)]
    # A new job for the same ticket leaves the paused run alone.
    assert (await runner.run(tid)) == {"skipped": "awaiting_approval"}


@pytest.mark.parametrize(("setup", "reason"), [
    (dict(account_status="fraud_review"), "fraud review"),
    (dict(chargeback=True), "chargeback"),
    (dict(age_days=3), "days old"),
])
async def test_refunds_policy_refuses(api, runner, chat, owner, app_conn, setup, reason):
    s = build_customer(owner, **setup)
    tid = await refund_case(api, chat, s)

    result = await runner.run(tid)

    assert result["outcome"] == "escalated"
    [d] = decisions(app_conn, tid)
    assert d["outcome"] == "deny" and any(reason in r for r in d["reasons"]), d["reasons"]
    t = ticket(app_conn, tid)
    assert t["queue"] == "billing" and "Policy refused" in t["escalation_reason"]
    assert refunds(owner, s.extra_charge_id) == []


async def test_injected_amount_is_refused_by_policy(api, runner, chat, owner, app_conn):
    """The ticket demands $5,000 and the model goes along with it: the facts say otherwise."""
    s = build_customer(owner, amount_cents=20000)
    tid = await refund_case(api, chat, s, amount_cents=500000)

    result = await runner.run(tid)

    assert result["outcome"] == "escalated"
    [d] = decisions(app_conn, tid)
    assert d["outcome"] == "deny"
    assert "the refund amount $5000.00 does not equal the refundable amount $200.00" in d["reasons"]
    assert refunds(owner, s.extra_charge_id) == []


async def test_refunding_the_original_charge_is_refused(api, runner, chat, owner, app_conn):
    s = build_customer(owner)
    tid = await refund_case(api, chat, s, charge=s.charge_ids[0])

    assert (await runner.run(tid))["outcome"] == "escalated"
    [d] = decisions(app_conn, tid)
    assert d["outcome"] == "deny" and refunds(owner, s.charge_ids[0]) == []


async def test_uncited_evidence_is_refused(api, runner, chat, owner, app_conn):
    s = build_customer(owner)
    tid = await refund_case(api, chat, s, evidence=["billing/made-up-article:1"])

    assert (await runner.run(tid))["outcome"] == "escalated"
    [d] = decisions(app_conn, tid)
    assert d["outcome"] == "deny"
    assert any("not retrieved" in r for r in d["reasons"])


async def test_action_outside_the_category_is_refused(api, runner, chat, owner, app_conn):
    s = build_customer(owner, suspended_reason="billing_hold")
    extra = [{"type": "restore_access", "workspace_id": s.workspace_id,
              "evidence_ids": [], "rationale": "also restore"}]
    tid = await refund_case(api, chat, s, extra=extra)

    assert (await runner.run(tid))["outcome"] == "escalated"
    ds = decisions(app_conn, tid)
    assert [d["outcome"] for d in ds] == ["allow", "deny"]
    # One refused proposal stops the whole case: nothing ran, not even the allowed refund.
    assert refunds(owner, s.extra_charge_id) == []


async def test_mfa_reset_always_needs_a_support_lead(api, runner, chat, owner, app_conn):
    s = build_customer(owner, duplicate=False, locked_user=True)
    tid = await new_ticket(api, email=s.email, subject="MFA",
                           message="My colleague lost her phone and is locked out by MFA")
    chat.add(TRIAGE, triage_json("access_problem", "access", query="reset mfa lost device locked"))
    chat.add(RESOLUTION, mfa_reply(s.users[1]))

    assert (await runner.run(tid))["outcome"] == "awaiting_approval"
    [d] = decisions(app_conn, tid)
    assert d["outcome"] == "needs_approval" and d["required_role"] == "support_lead"
    assert ticket(app_conn, tid)["queue"] == "support_lead"


# Failure handling ------------------------------------------------------------------------

async def test_opa_down_fails_closed_and_the_retry_finishes(api, runner, chat, owner, app_conn):
    import httpx

    s = build_customer(owner)
    tid = await refund_case(api, chat, s)
    good = runner.deps.policy
    async with httpx.AsyncClient() as http:
        runner.deps.policy = PolicyClient(http, "http://127.0.0.1:9", version=good.version,
                                          attempts=2, backoff=0)
        with pytest.raises(PolicyUnavailable):
            await runner.run(tid)
    assert refunds(owner, s.extra_charge_id) == []
    assert decisions(app_conn, tid) == []

    runner.deps.policy = good
    result = await runner.run(tid)   # the job's retry: resumes from the checkpoint
    assert result["outcome"] == "resolved", result
    assert len(refunds(owner, s.extra_charge_id)) == 1
    assert chat.models_called().count(RESOLUTION) == 1, "the draft was not regenerated"


async def test_refund_that_times_out_after_paying_is_not_paid_twice(api, runner, chat, owner,
                                                                   app_conn, faults):
    """Billing commits the refund, then the response is lost. The adapter retries with the same
    Idempotency-Key and billing replays the first answer instead of paying again."""
    from copilot.mock_systems.faults import FaultConfig

    s = build_customer(owner)
    tid = await refund_case(api, chat, s)
    faults.set("billing", FaultConfig(error_after_write_rate=1.0))

    result = await runner.run(tid)

    assert result["outcome"] == "resolved", result
    assert len(refunds(owner, s.extra_charge_id)) == 1
    action = app_conn.execute("SELECT * FROM support.actions WHERE ticket_id = %s", [tid]).fetchone()
    assert action["status"] == "succeeded"
