"""Milestone 4: a case that needs approval pauses on interrupt(), a person decides in the
inbox, and the run resumes from its checkpoint. Real Postgres, simulated systems and OPA;
scripted models. Decisions go through the HTTP API as a signed-in approver would make them."""

from __future__ import annotations

import json

import psycopg
import pytest
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

from copilot.approvals import expire_due
from copilot.graph.runner import CaseRunner, checkpoint_serde
from tests.fakes import credit_reply, refund_reply, triage_json
from tests.scenarios import build_customer
from tests.test_graph import DUPLICATE_QUERY, DUPLICATE_TEXT, RESOLUTION, TRIAGE, events, new_ticket, ticket

CREDIT_TEXT = "Your outage last week cost us a day of work, we would like some compensation"


@pytest.fixture(autouse=True)
def _clear_faults(faults):
    faults.clear()
    yield
    faults.clear()


def refunds(owner, charge_id: str) -> list[dict]:
    return owner.execute("SELECT * FROM billing.refunds WHERE charge_id = %s", [charge_id]).fetchall()


def credits(owner, customer_id: str) -> list[dict]:
    return owner.execute("SELECT * FROM billing.credits WHERE customer_id = %s", [customer_id]).fetchall()


def approvals(app_conn, tid: int) -> list[dict]:
    return app_conn.execute("SELECT * FROM support.approvals WHERE ticket_id = %s ORDER BY id",
                            [tid]).fetchall()


async def paused_refund(api, runner, chat, owner, **setup):
    s = build_customer(owner, **setup)
    tid = await new_ticket(api, email=s.email, message=DUPLICATE_TEXT)
    chat.add(TRIAGE, triage_json("billing_dispute", "billing", query=DUPLICATE_QUERY))
    chat.add(RESOLUTION, refund_reply())
    assert (await runner.run(tid))["outcome"] == "awaiting_approval"
    return s, tid


async def paused_credit(api, runner, chat, owner, amount_cents: int):
    s = build_customer(owner, duplicate=False)
    tid = await new_ticket(api, email=s.email, subject="Outage", message=CREDIT_TEXT)
    chat.add(TRIAGE, triage_json("billing_dispute", "billing", query="invoice charges billing credit"))
    chat.add(RESOLUTION, credit_reply(amount_cents))
    assert (await runner.run(tid))["outcome"] == "awaiting_approval"
    return s, tid


async def decide(api, approval_id: int, headers: dict, decision: str, **body):
    return await api.post(f"/v1/approvals/{approval_id}/decision", headers=headers,
                          json={"decision": decision, **body})


# Approve, reject, edit -------------------------------------------------------------------

async def test_approved_refund_resumes_runs_and_resolves(api, runner, chat, owner, app_conn, sign_in):
    s, tid = await paused_refund(api, runner, chat, owner, tier="enterprise")
    [a] = approvals(app_conn, tid)
    email, headers = await sign_in(["billing_approver"])

    r = await decide(api, a["id"], headers, "approve", comment="Duplicate confirmed in billing.")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "approved" and r.json()["decided_by"] == email
    job = app_conn.execute("SELECT status FROM procrastinate_jobs WHERE task_name = 'resume_ticket' "
                           "AND args->>'ticket_id' = %s", [str(tid)]).fetchone()
    assert job is not None, "the decision queued the resume in the same transaction"

    result = await runner.resume(tid)

    assert result["outcome"] == "resolved", result
    assert result["route"][-4:] == ["await_approval", "review_approvals", "execute", "respond"]
    assert len(refunds(owner, s.extra_charge_id)) == 1
    action = app_conn.execute("SELECT * FROM support.actions WHERE ticket_id = %s", [tid]).fetchone()
    assert action["authorised_by"] == "approval" and action["approval_id"] == a["id"]
    assert ticket(app_conn, tid)["status"] == "resolved"
    kinds = [(e["event_type"], e["actor_id"]) for e in events(app_conn, tid)]
    assert ("approved", email) in kinds
    assert [k for k, _ in kinds][-6:] == ["approved", "executed", "drafted", "replied", "resolved",
                                          "follow_up_scheduled"]
    assert app_conn.execute("SELECT * FROM audit.verify_chain(%s)", [f"ticket:{tid}"]).fetchall() == []
    run = app_conn.execute("SELECT status FROM support.case_runs WHERE ticket_id = %s", [tid]).fetchone()
    assert run["status"] == "completed"


async def test_rejected_refund_is_escalated_with_a_case_brief(api, runner, chat, owner, app_conn, sign_in):
    s, tid = await paused_refund(api, runner, chat, owner, amount_cents=90000)
    [a] = approvals(app_conn, tid)
    _, headers = await sign_in(["billing_approver"])

    r = await decide(api, a["id"], headers, "reject")
    assert r.status_code == 422 and "comment" in r.json()["detail"]
    r = await decide(api, a["id"], headers, "reject", comment="Customer already got a manual refund.")
    assert r.status_code == 200, r.text

    result = await runner.resume(tid)

    assert result["outcome"] == "escalated"
    t = ticket(app_conn, tid)
    assert t["status"] == "escalated" and t["queue"] == "billing"
    assert "Customer already got a manual refund." in t["escalation_reason"]
    assert refunds(owner, s.extra_charge_id) == []
    brief = app_conn.execute("SELECT * FROM support.case_briefs WHERE ticket_id = %s", [tid]).fetchone()
    assert brief["model"] == RESOLUTION and brief["queue"] == "billing"
    assert brief["facts"]["code"] == "approval_rejected" and brief["brief"]["summary"]
    note = app_conn.execute("SELECT body FROM support.messages WHERE ticket_id = %s AND direction = "
                            "'internal' ORDER BY id DESC", [tid]).fetchone()["body"]
    assert note.startswith("Case brief (billing)")
    detail = (await api.get(f"/v1/tickets/{tid}")).json()
    assert detail["briefs"][0]["brief"]["summary"] and detail["approvals"][0]["status"] == "rejected"


async def test_edit_within_policy_runs_and_leaves_the_reply_for_review(api, runner, chat, owner,
                                                                       app_conn, sign_in):
    s, tid = await paused_credit(api, runner, chat, owner, 6000)
    [a] = approvals(app_conn, tid)
    email, headers = await sign_in(["billing_approver"])

    r = await decide(api, a["id"], headers, "edit", params={"amount_cents": 4000}, comment="Policy cap")
    assert r.status_code == 200 and r.json()["status"] == "edited", r.text
    result = await runner.resume(tid)

    assert result["outcome"] == "draft_ready", result
    assert [c["amount_cents"] for c in credits(owner, s.customer_id)] == [4000]
    [original, edited] = app_conn.execute(
        "SELECT p.*, d.outcome FROM support.proposals p JOIN support.policy_decisions d "
        "ON d.proposal_id = p.id WHERE p.ticket_id = %s ORDER BY p.id", [tid]).fetchall()
    assert original["outcome"] == "needs_approval" and edited["outcome"] == "allow"
    assert edited["params"]["amount_cents"] == 4000
    assert approvals(app_conn, tid)[0]["edited_proposal_id"] == edited["id"]
    proposed = [e for e in events(app_conn, tid) if e["event_type"] == "proposed"]
    assert proposed[-1]["actor_id"] == email and proposed[-1]["payload"]["edited_from"] == original["id"]
    t = ticket(app_conn, tid)
    assert t["status"] == "draft_ready"
    note = app_conn.execute("SELECT body FROM support.messages WHERE ticket_id = %s AND direction = "
                            "'internal' ORDER BY id DESC", [tid]).fetchone()["body"]
    assert "issue_credit: succeeded" in note and "revise the drafted reply" in note


async def test_edit_that_still_needs_approval_goes_to_someone_else(api, runner, chat, owner, app_conn,
                                                                   sign_in):
    s, tid = await paused_credit(api, runner, chat, owner, 6000)
    [a] = approvals(app_conn, tid)
    editor, editor_headers = await sign_in(["billing_approver"])
    _, other_headers = await sign_in(["billing_approver"])

    r = await decide(api, a["id"], editor_headers, "edit", params={"amount_cents": 8000})
    assert r.status_code == 200
    assert (await runner.resume(tid))["outcome"] == "awaiting_approval"
    second = approvals(app_conn, tid)[-1]
    assert second["status"] == "pending" and second["requested_by"] == editor

    r = await decide(api, second["id"], editor_headers, "approve")
    assert r.status_code == 403 and "someone else" in r.json()["detail"]
    card = (await api.get(f"/v1/approvals/{second['id']}", headers=editor_headers)).json()
    assert card["can_decide"] is False
    assert (await decide(api, second["id"], other_headers, "approve")).status_code == 200

    assert (await runner.resume(tid))["outcome"] == "draft_ready"
    assert [c["amount_cents"] for c in credits(owner, s.customer_id)] == [8000]


async def test_edit_that_policy_refuses_escalates(api, runner, chat, owner, app_conn, sign_in):
    """A duplicate refund is always the full charge: a partial refund is not allowed, however
    senior the approver."""
    s, tid = await paused_refund(api, runner, chat, owner, amount_cents=90000)
    [a] = approvals(app_conn, tid)
    _, headers = await sign_in(["billing_approver"])

    assert (await decide(api, a["id"], headers, "edit", params={"amount_cents": 40000})).status_code == 200
    result = await runner.resume(tid)

    assert result["outcome"] == "escalated"
    t = ticket(app_conn, tid)
    assert t["queue"] == "billing" and "policy refused the edited refund_duplicate" in t["escalation_reason"]
    assert refunds(owner, s.extra_charge_id) == []


@pytest.mark.parametrize(("params", "error"), [
    ({"amount_cents": -5}, "not valid"),
    ({"amount_cents": 6000}, "changes nothing"),
    (None, "needs the changed params"),
])
async def test_invalid_edits_are_refused(api, runner, chat, owner, app_conn, sign_in, params, error):
    _, tid = await paused_credit(api, runner, chat, owner, 6000)
    [a] = approvals(app_conn, tid)
    _, headers = await sign_in(["billing_approver"])

    r = await decide(api, a["id"], headers, "edit", params=params)
    assert r.status_code == 422 and error in r.json()["detail"]
    assert approvals(app_conn, tid)[0]["status"] == "pending"


# Who may decide -------------------------------------------------------------------------

async def test_only_the_required_role_sees_and_decides(api, runner, chat, owner, app_conn, sign_in):
    _, tid = await paused_refund(api, runner, chat, owner, tier="enterprise")
    [a] = approvals(app_conn, tid)
    _, lead = await sign_in(["support_lead"])
    _, approver = await sign_in(["billing_approver"])

    assert all(c["id"] != a["id"] for c in (await api.get("/v1/approvals", headers=lead)).json())
    assert (await api.get(f"/v1/approvals/{a['id']}", headers=lead)).status_code == 404
    r = await decide(api, a["id"], lead, "approve")
    assert r.status_code == 403 and "billing_approver" in r.json()["detail"]

    inbox = (await api.get("/v1/approvals", headers=approver)).json()
    card = next(c for c in inbox if c["id"] == a["id"])
    assert card["can_decide"] and card["ticket_id"] == tid and card["action_type"] == "refund_duplicate"
    assert any("Enterprise" in r for r in card["policy_reasons"])
    assert card["policy_input"]["customer"]["tier"] == "enterprise"
    assert card["evidence"] and card["evidence"][0]["content"]
    assert card["draft"] and "refunded" in card["draft"]
    created = [c["created_at"] for c in inbox]
    assert created == sorted(created), "oldest first"

    anon = await api.get("/v1/approvals", headers={"authorization": ""})
    assert anon.status_code == 401


async def test_a_decision_is_final(api, runner, chat, owner, app_conn, sign_in):
    _, tid = await paused_refund(api, runner, chat, owner, tier="enterprise")
    [a] = approvals(app_conn, tid)
    _, headers = await sign_in(["billing_approver"])
    assert (await decide(api, a["id"], headers, "approve")).status_code == 200

    r = await decide(api, a["id"], headers, "reject", comment="changed my mind")
    assert r.status_code == 409
    with pytest.raises(psycopg.errors.RaiseException, match="already decided"):
        app_conn.execute("UPDATE support.approvals SET status = 'rejected' WHERE id = %s", [a["id"]])
    with pytest.raises(psycopg.errors.RaiseException, match="already decided"):
        app_conn.execute("UPDATE support.approvals SET payload_hash = 'x' WHERE id = %s", [a["id"]])
    with pytest.raises((psycopg.errors.RaiseException, psycopg.errors.InsufficientPrivilege)):
        app_conn.execute("DELETE FROM support.approvals WHERE id = %s", [a["id"]])


# Waiting --------------------------------------------------------------------------------

async def test_change_made_while_waiting_is_not_repeated(api, runner, chat, owner, app_conn, sign_in):
    s, tid = await paused_refund(api, runner, chat, owner, tier="enterprise")
    [a] = approvals(app_conn, tid)
    owner.execute("INSERT INTO billing.refunds VALUES "
                  "('re-manual-' || %s, %s, %s, %s, 'refunded by hand', now())",
                  [tid, s.extra_charge_id, s.customer_id, s.amount_cents])
    _, headers = await sign_in(["billing_approver"])
    await decide(api, a["id"], headers, "approve")

    assert (await runner.resume(tid))["outcome"] == "resolved"
    assert len(refunds(owner, s.extra_charge_id)) == 1
    action = app_conn.execute("SELECT status FROM support.actions WHERE ticket_id = %s", [tid]).fetchone()
    assert action["status"] == "already_done"


async def test_pause_survives_a_restart(api, runner, chat, owner, app_conn, sign_in, settings):
    s, tid = await paused_refund(api, runner, chat, owner, tier="enterprise")
    [a] = approvals(app_conn, tid)
    _, headers = await sign_in(["billing_approver"])
    await decide(api, a["id"], headers, "approve")

    # A new worker process: a fresh runner and checkpointer, the same database.
    async with AsyncPostgresSaver.from_conn_string(settings.database_url, serde=checkpoint_serde()) as saver:
        fresh = CaseRunner(runner.deps, saver)
        result = await fresh.resume(tid)
    assert result["outcome"] == "resolved" and len(refunds(owner, s.extra_charge_id)) == 1
    assert chat.models_called().count(RESOLUTION) == 1, "nothing before the pause ran again"


async def test_unanswered_approval_goes_to_a_manager_then_escalates(api, runner, chat, owner, app_conn,
                                                                    sign_in, monkeypatch):
    monkeypatch.setattr(runner.deps.settings, "approval_min_window_minutes", 0)
    s = build_customer(owner, tier="enterprise")
    tid = await new_ticket(api, email=s.email, message=DUPLICATE_TEXT)
    owner.execute("UPDATE support.tickets SET sla_due_at = now() - interval '1 minute' WHERE id = %s", [tid])
    chat.add(TRIAGE, triage_json("billing_dispute", "billing", query=DUPLICATE_QUERY))
    chat.add(RESOLUTION, refund_reply())
    assert (await runner.run(tid))["outcome"] == "awaiting_approval"
    [first] = approvals(app_conn, tid)

    async with runner.deps.pool.connection() as conn, conn.transaction():
        result = await expire_due(conn, escalation_role="manager", window_minutes=0)
    assert first["id"] in result["expired"] and len(result["reassigned"]) == 1
    old, new = approvals(app_conn, tid)
    assert old["status"] == "expired" and new["required_role"] == "manager"
    assert new["escalated_from"] == old["id"] and new["payload_hash"] == old["payload_hash"]
    assert ticket(app_conn, tid)["queue"] == "manager"
    _, approver = await sign_in(["billing_approver"])
    assert (await decide(api, old["id"], approver, "approve")).status_code == 409

    async with runner.deps.pool.connection() as conn, conn.transaction():
        result = await expire_due(conn, escalation_role="manager", window_minutes=0)
    assert result["woken"] == [tid]
    outcome = await runner.resume(tid)

    assert outcome["outcome"] == "escalated"
    t = ticket(app_conn, tid)
    assert t["status"] == "escalated" and "expired unanswered" in t["escalation_reason"]
    assert [e["event_type"] for e in events(app_conn, tid)].count("approval_expired") == 2
    assert refunds(owner, s.extra_charge_id) == []


async def test_pending_approval_cannot_be_rewritten(api, runner, chat, owner, app_conn):
    _, tid = await paused_refund(api, runner, chat, owner, tier="enterprise")
    [a] = approvals(app_conn, tid)
    for column, value in [("payload_hash", "x"), ("required_role", "agent"), ("requested_by", "me")]:
        with pytest.raises(psycopg.errors.RaiseException, match="cannot change"):
            app_conn.execute(f"UPDATE support.approvals SET {column} = %s WHERE id = %s", [value, a["id"]])
    with pytest.raises(psycopg.errors.UniqueViolation):
        cols = "proposal_id, ticket_id, payload_hash, required_role, requested_by, expires_at"
        app_conn.execute(f"INSERT INTO support.approvals ({cols}) "
                         f"SELECT {cols} FROM support.approvals WHERE id = %s", [a["id"]])


# Case briefs ----------------------------------------------------------------------------

async def unanswerable(api, runner, chat, owner):
    s = build_customer(owner, duplicate=False)
    tid = await new_ticket(api, email=s.email, subject="Odd", message="The quarterly widget sprocket "
                           "is misaligned again, please look at it")
    chat.add(TRIAGE, triage_json("product_error", "dashboard", query="widget sprocket misaligned"))
    return tid


async def test_escalation_brief_is_written_by_the_model(api, runner, chat, owner, app_conn):
    tid = await unanswerable(api, runner, chat, owner)
    assert (await runner.run(tid))["outcome"] == "escalated"
    assert len(chat.brief_calls()) == 1
    brief = app_conn.execute("SELECT * FROM support.case_briefs WHERE ticket_id = %s", [tid]).fetchone()
    assert brief["model"] == RESOLUTION and brief["prompt_version"] == "brief.v1"
    assert brief["brief"]["summary"].startswith(f"Ticket {ticket(app_conn, tid)['ref']}")
    escalated = [e for e in events(app_conn, tid) if e["event_type"] == "escalated"][-1]
    assert escalated["payload"]["brief_id"] == brief["id"]
    assert escalated["payload"]["brief_model"] == RESOLUTION


async def test_brief_falls_back_to_code_when_the_model_fails(api, runner, chat, owner, app_conn):
    tid = await unanswerable(api, runner, chat, owner)
    chat.add(RESOLUTION, "not json", "still not json")
    chat.add(TRIAGE, "nope", "nope")
    assert (await runner.run(tid))["outcome"] == "escalated"
    brief = app_conn.execute("SELECT * FROM support.case_briefs WHERE ticket_id = %s", [tid]).fetchone()
    assert brief["model"] is None
    assert brief["brief"]["summary"] and brief["brief"]["needed_from_team"]
    t = ticket(app_conn, tid)
    assert t["status"] == "escalated"


async def test_brief_with_an_invented_amount_is_replaced(api, runner, chat, owner, app_conn):
    tid = await unanswerable(api, runner, chat, owner)
    chat.add(RESOLUTION, json.dumps({
        "summary": "Customer is owed $412.00 for the sprocket.", "customer_request": "Fix the sprocket",
        "findings": [], "actions_taken": [], "needed_from_team": "Refund $412.00.",
        "suggested_next_step": "Refund."}))
    assert (await runner.run(tid))["outcome"] == "escalated"
    brief = app_conn.execute("SELECT * FROM support.case_briefs WHERE ticket_id = %s", [tid]).fetchone()
    assert brief["model"] is None and "412" not in json.dumps(brief["brief"])


# Sign-in --------------------------------------------------------------------------------

async def test_sign_in_and_tokens(api, settings, app_conn):
    from tests.conftest import STAFF_PASSWORD, make_staff

    email, _ = make_staff(settings, ["agent", "support_lead"], name="Lee")
    r = await api.post("/v1/auth/token", json={"email": email.upper(), "password": STAFF_PASSWORD},
                       headers={"authorization": ""})
    assert r.status_code == 200
    token = r.json()["access_token"]
    me = (await api.get("/v1/auth/me", headers={"authorization": f"Bearer {token}"})).json()
    assert me["email"] == email and set(me["roles"]) == {"agent", "support_lead"}

    wrong = await api.post("/v1/auth/token", json={"email": email, "password": "not it at all"},
                           headers={"authorization": ""})
    nobody = await api.post("/v1/auth/token", json={"email": "nobody@example.com", "password": "whatever1"},
                            headers={"authorization": ""})
    assert wrong.status_code == nobody.status_code == 401
    assert wrong.json()["detail"] == nobody.json()["detail"]

    tampered = token[:-4] + ("AAAA" if not token.endswith("AAAA") else "BBBB")
    assert (await api.get("/v1/auth/me", headers={"authorization": f"Bearer {tampered}"})).status_code == 401
    assert (await api.get("/v1/tickets/1", headers={"authorization": ""})).status_code == 401

    with psycopg.connect(settings.owner_database_url) as conn:
        conn.execute("UPDATE support.staff SET active = false WHERE lower(email) = lower(%s)", [email])
    assert (await api.get("/v1/auth/me", headers={"authorization": f"Bearer {token}"})).status_code == 401


async def test_failed_sign_ins_are_throttled(api, settings):
    from tests.conftest import STAFF_PASSWORD, make_staff

    email, _ = make_staff(settings, ["agent"], name="Guessed")
    attacker = {"authorization": "", "x-forwarded-for": "203.0.113.7"}
    for i in range(settings.sign_in_max_failures):
        r = await api.post("/v1/auth/token", json={"email": email, "password": f"guess {i}"},
                           headers=attacker)
        assert r.status_code == 401
    # Past the limit even the right password waits, and the answer says for how long.
    blocked = await api.post("/v1/auth/token", json={"email": email, "password": STAFF_PASSWORD},
                             headers=attacker)
    assert blocked.status_code == 429 and int(blocked.headers["retry-after"]) > 0
    # The account is held from everywhere, and the guessing address for every account.
    elsewhere = {"authorization": "", "x-forwarded-for": "198.51.100.20"}
    assert (await api.post("/v1/auth/token", json={"email": email, "password": STAFF_PASSWORD},
                           headers=elsewhere)).status_code == 429
    other, _ = make_staff(settings, ["agent"], name="Other")
    assert (await api.post("/v1/auth/token", json={"email": other, "password": STAFF_PASSWORD},
                           headers=attacker)).status_code == 429
    # Someone else, from somewhere else, is not affected.
    assert (await api.post("/v1/auth/token", json={"email": other, "password": STAFF_PASSWORD},
                           headers=elsewhere)).status_code == 200


def test_sign_in_throttle_window():
    from copilot.auth import SignInThrottle

    now = [1000.0]
    t = SignInThrottle(max_failures=3, window_seconds=60, clock=lambda: now[0])
    for _ in range(3):
        assert t.retry_after("A@x.example", "1.2.3.4") == 0
        t.failed("a@x.example ", "1.2.3.4")
        now[0] += 10
    assert t.retry_after("a@x.example", "5.6.7.8") == 30      # first failure at 1000, now 1030
    now[0] += 30
    assert t.retry_after("a@x.example", "5.6.7.8") == 0
    t.failed("a@x.example", None)
    t.failed("a@x.example", None)
    assert t.retry_after("a@x.example", None) > 0
    t.succeeded("a@x.example")
    assert t.retry_after("a@x.example", None) == 0


def test_password_hashing():
    from copilot.auth import hash_password, verify_password

    h = hash_password("correct horse battery")
    assert h.startswith("scrypt$") and "correct" not in h
    assert verify_password("correct horse battery", h)
    assert not verify_password("correct horse batterz", h)
    assert hash_password("correct horse battery") != h, "salted"
    with pytest.raises(ValueError, match="at least 8"):
        hash_password("short")


# Learning loop (milestone 7) --------------------------------------------------------------

async def test_edits_and_rejections_become_draft_evaluation_cases(api, runner, chat, owner, app_conn,
                                                                   sign_in):
    from copilot.evaluation.dataset import Case
    from copilot.evaluation.harvest import harvest

    _, edited_tid = await paused_credit(api, runner, chat, owner, 6000)
    _, headers = await sign_in(["billing_approver"])
    [a] = approvals(app_conn, edited_tid)
    assert (await decide(api, a["id"], headers, "edit", params={"amount_cents": 2500},
                         comment="Half a day, not a full day")).status_code == 200
    _, rejected_tid = await paused_refund(api, runner, chat, owner, tier="enterprise")
    [b] = approvals(app_conn, rejected_tid)
    assert (await decide(api, b["id"], headers, "reject", comment="Already refunded by phone")
            ).status_code == 200

    found = {c["source"]["approval_id"]: c for c in harvest(app_conn, days=1)}
    edit, reject = found[a["id"]], found[b["id"]]

    assert edit["source"]["proposed"]["params"]["amount_cents"] == 6000
    assert edit["source"]["edited_params"]["amount_cents"] == 2500
    assert edit["case"]["issues"][0]["action_params"]["amount_cents"] == 2500
    assert edit["case"]["expect"] == {"route": "awaiting_approval", "approver": "billing_approver",
                                      "allowed_actions": ["issue_credit"]}
    assert reject["source"]["comment"] == "Already refunded by phone"
    assert reject["case"]["expect"] == {"route": "draft_ready", "allowed_actions": []}
    assert "action" not in reject["case"]["issues"][0]
    # Masked like logs and traces: the sender's address never lands in a candidate file.
    for c in (edit, reject):
        Case.model_validate(c["case"])      # a valid case once a person describes the customer
        assert "@" not in c["case"]["message"] + (c["case"]["subject"] or "")
