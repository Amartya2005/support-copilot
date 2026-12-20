"""The executor and the database rules behind it, without the graph: a proposal and a
decision are written directly, then the executor is asked to act on them."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import psycopg
import pytest
from psycopg.types.json import Jsonb

from copilot.actions.executor import Executor, NotAuthorised
from copilot.actions.types import idempotency_key, payload_hash
from copilot.adapters import AdapterUnavailable, build_adapters
from copilot.db import open_pool
from copilot.mock_systems.faults import FaultConfig
from tests.scenarios import Scenario, build_customer


@pytest.fixture
async def executor(settings, systems):
    systems_app, faults = systems
    faults.clear()
    pool = await open_pool(settings.database_url)
    adapters = build_adapters(settings, transport=httpx.ASGITransport(app=systems_app),
                              backoff_multiplier=0)
    yield Executor(pool, adapters)
    faults.clear()
    await adapters.aclose()
    await pool.close()


async def open_ticket(api, s: Scenario) -> int:
    r = await api.post("/v1/intake/web-form", json={"email": s.email, "subject": "Charged twice",
                                                    "message": "I was charged twice"})
    assert r.status_code == 202, r.text
    return r.json()["ticket_id"]


def propose(app_conn, tid: int, action_type: str, params: dict, *, outcome: str | None = "allow",
            decided_hash: str | None = None) -> int:
    digest = payload_hash(action_type, params)
    proposal_id = app_conn.execute(
        "INSERT INTO support.proposals (ticket_id, action_type, params, evidence_ids, payload_hash, "
        "idempotency_key) VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
        [tid, action_type, Jsonb(params), ["policies/refund-policy:1"], digest,
         idempotency_key(tid, action_type, params)]).fetchone()["id"]
    if outcome:
        app_conn.execute(
            "INSERT INTO support.policy_decisions (proposal_id, outcome, required_role, reasons, input, "
            "policy_version, payload_hash) VALUES (%s, %s, %s, %s, '{}', 'test', %s)",
            [proposal_id, outcome, "billing_approver" if outcome == "needs_approval" else None,
             Jsonb([]), decided_hash or digest])
    return proposal_id


def refund_params(s: Scenario) -> dict:
    return {"invoice_id": s.invoice_id, "charge_id": s.extra_charge_id, "amount_cents": s.amount_cents}


def refunds(owner, s: Scenario) -> list[dict]:
    return owner.execute("SELECT * FROM billing.refunds WHERE charge_id = %s",
                         [s.extra_charge_id]).fetchall()


# Idempotency -----------------------------------------------------------------------------

async def test_running_an_action_twice_refunds_once(api, executor, owner, app_conn):
    s = build_customer(owner)
    tid = await open_ticket(api, s)
    pid = propose(app_conn, tid, "refund_duplicate", refund_params(s))

    first = await executor.run(pid)
    second = await executor.run(pid)

    assert first.status == "succeeded" and not first.replayed
    assert second.status == "succeeded" and second.replayed and second.action_id == first.action_id
    assert len(refunds(owner, s)) == 1
    executed = app_conn.execute("SELECT count(*) AS n FROM audit.events WHERE ticket_id = %s AND "
                                "event_type = 'executed'", [tid]).fetchone()["n"]
    assert executed == 1


async def test_billing_down_leaves_the_action_started_and_the_retry_completes(
        api, executor, owner, app_conn, faults):
    s = build_customer(owner)
    tid = await open_ticket(api, s)
    pid = propose(app_conn, tid, "refund_duplicate", refund_params(s))

    # Up for the pre-check read, down for the write: the job fails and will be retried.
    original = executor.adapters.billing.create_refund

    async def down(**kwargs):
        faults.set("billing", FaultConfig(error_rate=1.0))
        try:
            return await original(**kwargs)
        finally:
            faults.clear()

    executor.adapters.billing.create_refund = down
    with pytest.raises(AdapterUnavailable):
        await executor.run(pid)
    row = app_conn.execute("SELECT status FROM support.actions WHERE proposal_id = %s", [pid]).fetchone()
    assert row["status"] == "started" and refunds(owner, s) == []

    executor.adapters.billing.create_refund = original
    outcome = await executor.run(pid)
    assert outcome.status == "succeeded" and len(refunds(owner, s)) == 1


async def test_change_already_in_place_is_recorded_not_repeated(api, executor, owner, app_conn):
    s = build_customer(owner, duplicate=False, suspended_reason="billing_hold")
    tid = await open_ticket(api, s)
    pid = propose(app_conn, tid, "restore_access", {"workspace_id": s.workspace_id})
    # Someone restored the workspace by hand after the decision.
    owner.execute("UPDATE entitlements.workspaces SET status = 'active', suspended_reason = NULL "
                  "WHERE id = %s", [s.workspace_id])

    outcome = await executor.run(pid)

    assert outcome.status == "already_done"
    keys = owner.execute("SELECT count(*) AS n FROM entitlements.idempotency_keys WHERE key = %s",
                         [idempotency_key(tid, "restore_access", {"workspace_id": s.workspace_id})])
    assert keys.fetchone()["n"] == 0, "the write API was never called"


async def test_refused_write_is_recorded_as_failed(api, executor, owner, app_conn):
    s = build_customer(owner)
    tid = await open_ticket(api, s)
    params = {"invoice_id": s.invoice_id, "charge_id": "ch-999999", "amount_cents": s.amount_cents}
    pid = propose(app_conn, tid, "refund_duplicate", params)

    outcome = await executor.run(pid)

    assert outcome.status == "failed" and "404" in (outcome.error or "")
    assert (await executor.run(pid)).replayed, "a failed action is not retried automatically"


async def test_incident_is_opened_with_the_action(api, executor, owner, app_conn):
    s = build_customer(owner, duplicate=False)
    tid = await open_ticket(api, s)
    pid = propose(app_conn, tid, "create_incident", {"title": "Dashboards fail to load", "severity": "sev2"})

    outcome = await executor.run(pid)

    assert outcome.status == "succeeded" and outcome.result["severity"] == "sev2"
    inc = app_conn.execute("SELECT * FROM support.incidents WHERE opened_from = %s", [tid]).fetchone()
    assert inc["title"] == "Dashboards fail to load" and inc["status"] == "open"


# Authorisation ---------------------------------------------------------------------------

@pytest.mark.parametrize("outcome", [None, "deny", "needs_approval"])
async def test_nothing_runs_without_an_allow(api, executor, owner, app_conn, outcome):
    s = build_customer(owner)
    tid = await open_ticket(api, s)
    pid = propose(app_conn, tid, "refund_duplicate", refund_params(s), outcome=outcome)

    with pytest.raises(NotAuthorised):
        await executor.run(pid)
    assert refunds(owner, s) == []


async def test_allow_for_a_different_payload_does_not_count(api, executor, owner, app_conn):
    s = build_customer(owner)
    tid = await open_ticket(api, s)
    other = payload_hash("refund_duplicate", {**refund_params(s), "amount_cents": 1})
    pid = propose(app_conn, tid, "refund_duplicate", refund_params(s), decided_hash=other)

    with pytest.raises(NotAuthorised):
        await executor.run(pid)


async def test_approved_approval_authorises_and_expired_does_not(api, executor, owner, app_conn):
    s = build_customer(owner)
    tid = await open_ticket(api, s)
    params = refund_params(s)
    pid = propose(app_conn, tid, "refund_duplicate", params, outcome="needs_approval")

    def approve(expires: datetime) -> None:
        app_conn.execute(
            "INSERT INTO support.approvals (proposal_id, ticket_id, required_role, status, payload_hash, "
            "requested_by, decided_by, decided_at, expires_at) "
            "VALUES (%s, %s, 'billing_approver', 'approved', %s, 'copilot', 'dana', now(), %s)",
            [pid, tid, payload_hash("refund_duplicate", params), expires])

    approve(datetime.now(UTC) - timedelta(minutes=1))
    with pytest.raises(NotAuthorised):
        await executor.run(pid)

    approve(datetime.now(UTC) + timedelta(hours=1))
    outcome = await executor.run(pid)
    assert outcome.status == "succeeded" and len(refunds(owner, s)) == 1
    row = app_conn.execute("SELECT authorised_by FROM support.actions WHERE proposal_id = %s",
                           [pid]).fetchone()
    assert row["authorised_by"] == "approval"


# The database's own checks ---------------------------------------------------------------

async def test_database_refuses_an_action_without_authorisation(api, owner, app_conn):
    s = build_customer(owner)
    tid = await open_ticket(api, s)
    params = refund_params(s)
    pid = propose(app_conn, tid, "refund_duplicate", params, outcome="deny")
    decision = app_conn.execute("SELECT id FROM support.policy_decisions WHERE proposal_id = %s",
                                [pid]).fetchone()["id"]

    with pytest.raises(psycopg.errors.RaiseException, match="no allow decision"):
        app_conn.execute(
            "INSERT INTO support.actions (proposal_id, ticket_id, action_type, params, idempotency_key, "
            "authorised_by, policy_decision_id, status) "
            "VALUES (%s, %s, 'refund_duplicate', %s, %s, 'policy', %s, 'started')",
            [pid, tid, Jsonb(params), idempotency_key(tid, "refund_duplicate", params), decision])


async def test_database_refuses_params_that_differ_from_the_proposal(api, owner, app_conn):
    s = build_customer(owner)
    tid = await open_ticket(api, s)
    params = refund_params(s)
    pid = propose(app_conn, tid, "refund_duplicate", params)
    decision = app_conn.execute("SELECT id FROM support.policy_decisions WHERE proposal_id = %s",
                                [pid]).fetchone()["id"]

    with pytest.raises(psycopg.errors.RaiseException):
        app_conn.execute(
            "INSERT INTO support.actions (proposal_id, ticket_id, action_type, params, idempotency_key, "
            "authorised_by, policy_decision_id, status) "
            "VALUES (%s, %s, 'refund_duplicate', %s, %s, 'policy', %s, 'started')",
            [pid, tid, Jsonb({**params, "amount_cents": 999999}),
             idempotency_key(tid, "refund_duplicate", params), decision])


async def test_proposals_decisions_and_finished_actions_cannot_be_rewritten(api, executor, owner,
                                                                            app_conn):
    s = build_customer(owner)
    tid = await open_ticket(api, s)
    pid = propose(app_conn, tid, "refund_duplicate", refund_params(s))
    await executor.run(pid)

    for sql in ["UPDATE support.proposals SET params = '{}' WHERE id = %s",
                "DELETE FROM support.policy_decisions WHERE proposal_id = %s",
                "UPDATE support.actions SET params = '{}' WHERE proposal_id = %s"]:
        # Refused by the append-only triggers, or earlier by missing privileges.
        with pytest.raises((psycopg.errors.RaiseException, psycopg.errors.InsufficientPrivilege)):
            app_conn.execute(sql, [pid])
    assert app_conn.execute("SELECT count(*) AS n FROM support.unauthorised_actions").fetchone()["n"] == 0
