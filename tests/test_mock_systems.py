"""Simulated company systems: lookups, idempotent writes, fault injection."""

from __future__ import annotations

import time
import uuid

import pytest

from copilot.mock_systems.faults import FaultConfig


def _key() -> str:
    return f"test-{uuid.uuid4()}"


async def test_contact_lookup_is_case_insensitive(systems_client):
    r = await systems_client.get("/crm/contacts/lookup",
                                 params={"email": "Maya.Okafor@NORTHWIND.example"})
    assert r.status_code == 200
    assert r.json()["customer"]["id"] == "C-1001"
    assert r.json()["customer"]["tier"] == "business"
    assert (await systems_client.get("/crm/contacts/lookup",
                                     params={"email": "nobody@x.example"})).status_code == 404


async def test_worked_example_data_is_visible_through_the_api(systems_client, world):
    dup = world.scenarios["demo_business"]["duplicate"]
    invoices = (await systems_client.get("/billing/customers/C-1001/invoices")).json()
    current = next(i for i in invoices if i["id"] == dup["invoice_id"])
    assert [c["status"] for c in current["charges"]] == ["succeeded", "succeeded"]
    [ws] = (await systems_client.get("/entitlements/customers/C-1001/workspaces")).json()
    assert ws["status"] == "suspended" and ws["suspended_reason"] == "billing_hold"


async def _a_duplicate_charge(world, scenario: str) -> dict:
    return world.scenarios[scenario]["duplicate"]


async def test_refund_is_idempotent(systems_client, owner, world):
    dup = await _a_duplicate_charge(world, "demo_chargeback")
    body = {"charge_id": dup["duplicate_charge_id"], "amount_cents": 100, "reason": "duplicate"}
    key = _key()
    first = await systems_client.post("/billing/refunds", json=body, headers={"Idempotency-Key": key})
    second = await systems_client.post("/billing/refunds", json=body, headers={"Idempotency-Key": key})
    assert first.status_code == second.status_code == 201
    assert first.json()["id"] == second.json()["id"]
    assert second.headers.get("Idempotent-Replayed") == "true"
    n = owner.execute("SELECT count(*) AS n FROM billing.refunds WHERE charge_id = %s",
                      [dup["duplicate_charge_id"]]).fetchone()["n"]
    assert n == 1


async def test_reusing_a_key_for_a_different_request_is_refused(systems_client, world):
    dup = await _a_duplicate_charge(world, "demo_new_account")
    key = _key()
    body = {"charge_id": dup["duplicate_charge_id"], "amount_cents": 50, "reason": "duplicate"}
    assert (await systems_client.post("/billing/refunds", json=body,
                                      headers={"Idempotency-Key": key})).status_code == 201
    body["amount_cents"] = 60
    r = await systems_client.post("/billing/refunds", json=body, headers={"Idempotency-Key": key})
    assert r.status_code == 422


async def test_refund_cannot_exceed_the_charge(systems_client, world):
    dup = await _a_duplicate_charge(world, "demo_over_limit")
    body = {"charge_id": dup["duplicate_charge_id"], "amount_cents": dup["amount_cents"] + 1,
            "reason": "duplicate"}
    r = await systems_client.post("/billing/refunds", json=body, headers={"Idempotency-Key": _key()})
    assert r.status_code == 422 and "exceeds" in r.json()["detail"]


async def test_write_endpoints_require_an_idempotency_key(systems_client):
    r = await systems_client.post("/entitlements/workspaces/W-00001/restore")
    assert r.status_code == 422


async def test_retry_after_hidden_success_does_not_refund_twice(systems_client, faults, owner, world):
    """The timeout-after-commit case: the client sees an error, but the money moved."""
    dup = await _a_duplicate_charge(world, "demo_fraud_review")
    body = {"charge_id": dup["duplicate_charge_id"], "amount_cents": 10, "reason": "duplicate"}
    key = _key()
    faults.set("billing", FaultConfig(error_after_write_rate=1.0))
    first = await systems_client.post("/billing/refunds", json=body, headers={"Idempotency-Key": key})
    assert first.status_code == 503
    faults.clear("billing")
    retry = await systems_client.post("/billing/refunds", json=body, headers={"Idempotency-Key": key})
    assert retry.status_code == 201 and retry.headers.get("Idempotent-Replayed") == "true"
    n = owner.execute("SELECT count(*) AS n FROM billing.refunds WHERE charge_id = %s",
                      [dup["duplicate_charge_id"]]).fetchone()["n"]
    assert n == 1


async def test_fault_injection_errors_and_latency(systems_client, faults):
    faults.set("crm", FaultConfig(error_rate=1.0, error_status=502))
    r = await systems_client.get("/crm/customers/C-1001")
    assert r.status_code == 502
    # Other systems are unaffected.
    assert (await systems_client.get("/subs/customers/C-1001/subscription")).status_code == 200

    faults.set("crm", FaultConfig(latency_ms=150))
    start = time.monotonic()
    assert (await systems_client.get("/crm/customers/C-1001")).status_code == 200
    assert time.monotonic() - start >= 0.15


async def test_faults_are_settable_over_http(systems_client):
    r = await systems_client.put("/_faults/billing", json={"error_rate": 0.5})
    assert r.json()["billing"]["error_rate"] == 0.5
    assert (await systems_client.put("/_faults/nope", json={})).status_code == 404
    await systems_client.delete("/_faults")
    assert (await systems_client.get("/_faults")).json()["faults"] == {}


async def test_restore_workspace(systems_client, world):
    wid = world.scenarios["demo_failed_payment"]["workspace_id"]
    r = await systems_client.post(f"/entitlements/workspaces/{wid}/restore",
                                  headers={"Idempotency-Key": _key()})
    assert r.status_code == 200 and r.json()["status"] == "active"
    assert r.json()["suspended_reason"] is None


@pytest.mark.parametrize("path", ["/crm/customers/C-0000", "/subs/customers/C-0000/subscription"])
async def test_unknown_ids_are_404(systems_client, path):
    assert (await systems_client.get(path)).status_code == 404
