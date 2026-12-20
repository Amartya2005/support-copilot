"""The executor: the only path from a proposal to a write API.

It runs an action only if the database holds, for exactly this payload, a policy decision of
`allow` or an approved, unexpired approval (the payload hash must match; a database trigger
checks the same thing again on insert). Each action carries an idempotency key derived from
the ticket and the payload, stored under a unique constraint and sent to the system as the
`Idempotency-Key` header, so a retry after a crash or a timeout can never act twice.

Before acting it re-reads the account: if the change is already in place (someone fixed it
meanwhile), it records `already_done` and calls nothing.
"""

from __future__ import annotations

import logging
from typing import Any, Literal

from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel

from copilot import audit
from copilot.actions.types import payload_hash
from copilot.adapters import AdapterError, Adapters

log = logging.getLogger(__name__)


class NotAuthorised(Exception):
    """No allow decision or valid approval for this exact payload: nothing was run."""


class ActionOutcome(BaseModel):
    proposal_id: int
    action_id: int
    action_type: str
    status: Literal["succeeded", "already_done", "failed"]
    result: dict[str, Any] | None = None
    error: str | None = None
    replayed: bool = False   # the action had already finished; this call changed nothing


class Executor:
    def __init__(self, pool: AsyncConnectionPool, adapters: Adapters) -> None:
        self.pool = pool
        self.adapters = adapters

    async def run(self, proposal_id: int, *, actor: str = "executor") -> ActionOutcome:
        async with self.pool.connection() as conn:
            proposal, auth = await self._authorisation(conn, proposal_id)
            cur = await conn.execute("SELECT * FROM support.actions WHERE idempotency_key = %s",
                                     [proposal["idempotency_key"]])
            existing = await cur.fetchone()
        if existing and existing["status"] != "started":
            return self._outcome(existing, replayed=True)

        if existing is None:
            already = await self._already_done(proposal)
            async with self.pool.connection() as conn, conn.transaction():
                existing = await self._insert(conn, proposal, auth,
                                              "already_done" if already else "started",
                                              result={"already_done": already} if already else None)
                if already:
                    await self._audit(conn, proposal, existing, actor)
                    return self._outcome(existing)
        # 'started': first attempt, or resuming one a crash interrupted. The same key makes
        # the second call a replay of the first, never a second change.
        try:
            result = await self._call(proposal)
            status, error = "succeeded", None
        except AdapterError as exc:
            result, status, error = {"status_code": exc.status, "detail": exc.detail}, "failed", str(exc)
        async with self.pool.connection() as conn, conn.transaction():
            if proposal["action_type"] == "create_incident" and status == "succeeded":
                result = await self._open_incident(conn, proposal)
            cur = await conn.execute(
                "UPDATE support.actions SET status = %s, result = %s, error = %s, finished_at = now() "
                "WHERE id = %s RETURNING *", [status, Jsonb(result), error, existing["id"]])
            row = await cur.fetchone()
            await self._audit(conn, proposal, row, actor)
        return self._outcome(row)

    # Authorisation ------------------------------------------------------------------------

    async def _authorisation(self, conn, proposal_id: int) -> tuple[dict, dict]:
        cur = await conn.execute(
            "SELECT p.*, t.customer_id, t.ref FROM support.proposals p "
            "JOIN support.tickets t ON t.id = p.ticket_id WHERE p.id = %s", [proposal_id])
        proposal = await cur.fetchone()
        if proposal is None:
            raise NotAuthorised(f"proposal {proposal_id} does not exist")
        expected = payload_hash(proposal["action_type"], proposal["params"])
        if proposal["payload_hash"] != expected:
            raise NotAuthorised(f"proposal {proposal_id}: stored payload does not match its hash")
        cur = await conn.execute(
            "SELECT id, payload_hash FROM support.policy_decisions WHERE proposal_id = %s "
            "AND outcome = 'allow' ORDER BY id DESC LIMIT 1", [proposal_id])
        decision = await cur.fetchone()
        if decision and decision["payload_hash"] == expected:
            return proposal, {"authorised_by": "policy", "policy_decision_id": decision["id"]}
        cur = await conn.execute(
            "SELECT id, payload_hash FROM support.approvals WHERE proposal_id = %s "
            "AND status = 'approved' AND expires_at > now() ORDER BY id DESC LIMIT 1", [proposal_id])
        approval = await cur.fetchone()
        if approval and approval["payload_hash"] == expected:
            return proposal, {"authorised_by": "approval", "approval_id": approval["id"]}
        raise NotAuthorised(f"proposal {proposal_id} ({proposal['action_type']}) has no allow "
                            "decision or valid approval for this exact payload")

    async def _insert(self, conn, proposal: dict, auth: dict, status: str,
                      result: dict | None) -> dict:
        cur = await conn.execute(
            "INSERT INTO support.actions (proposal_id, ticket_id, action_type, params, idempotency_key, "
            "authorised_by, policy_decision_id, approval_id, status, result, finished_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
            "CASE WHEN %s = 'started' THEN NULL ELSE now() END) RETURNING *",
            [proposal["id"], proposal["ticket_id"], proposal["action_type"], Jsonb(proposal["params"]),
             proposal["idempotency_key"], auth["authorised_by"], auth.get("policy_decision_id"),
             auth.get("approval_id"), status, Jsonb(result) if result else None, status])
        return await cur.fetchone()

    # Live state and calls ------------------------------------------------------------------

    async def _already_done(self, proposal: dict) -> bool:
        """Re-read the account just before acting."""
        p, cid = proposal["params"], proposal["customer_id"]
        a = self.adapters
        match proposal["action_type"]:
            case "refund_duplicate":
                refunded = sum(r["amount_cents"] for r in await a.billing.refunds(cid)
                               if r["charge_id"] == p["charge_id"])
                return refunded >= p["amount_cents"]
            case "restore_access":
                ws = next((w for w in await a.entitlements.workspaces(cid) if w["id"] == p["workspace_id"]),
                          None)
                return ws is not None and ws["status"] == "active"
            case "change_plan":
                sub = await a.subs.subscription(cid)
                return bool(sub) and sub["plan_code"] == p["plan_code"] and (
                    p.get("seats") is None or sub["seats"] == p["seats"])
        return False

    async def _call(self, proposal: dict) -> dict[str, Any]:
        p, cid, key = proposal["params"], proposal["customer_id"], proposal["idempotency_key"]
        reason = f"{proposal['action_type']} for ticket {proposal['ref']}"
        a = self.adapters
        match proposal["action_type"]:
            case "refund_duplicate":
                return await a.billing.create_refund(
                    charge_id=p["charge_id"], amount_cents=p["amount_cents"],
                    reason=f"duplicate charge on {p['invoice_id']} ({proposal['ref']})", idempotency_key=key)
            case "issue_credit":
                return await a.billing.create_credit(customer_id=cid, amount_cents=p["amount_cents"],
                                                     reason=f"{p['reason']} ({proposal['ref']})",
                                                     idempotency_key=key)
            case "restore_access":
                return await a.entitlements.restore_workspace(workspace_id=p["workspace_id"],
                                                              idempotency_key=key)
            case "reset_mfa":
                return await a.entitlements.reset_mfa(email=p["user_email"], idempotency_key=key)
            case "change_plan":
                return await a.subs.change_plan(customer_id=cid, plan_code=p["plan_code"],
                                                seats=p.get("seats"), idempotency_key=key)
            case "create_incident":
                return {}   # internal: opened in the same transaction as the action's result
        raise NotAuthorised(f"no executor for {proposal['action_type']} ({reason})")

    async def _open_incident(self, conn, proposal: dict) -> dict[str, Any]:
        p = proposal["params"]
        cur = await conn.execute(
            "INSERT INTO support.incidents (title, severity, opened_from) VALUES (%s, %s, %s) "
            "RETURNING id, title, severity, status", [p["title"], p["severity"], proposal["ticket_id"]])
        return await cur.fetchone()

    # Records -------------------------------------------------------------------------------

    async def _audit(self, conn, proposal: dict, action: dict, actor: str) -> None:
        await audit.record(conn, ticket_id=proposal["ticket_id"], actor_type="node", actor_id=actor,
                           event_type="executed", payload={
                               "action_id": action["id"], "proposal_id": proposal["id"],
                               "action_type": action["action_type"], "params": action["params"],
                               "status": action["status"], "authorised_by": action["authorised_by"],
                               "policy_decision_id": action["policy_decision_id"],
                               "approval_id": action["approval_id"],
                               "idempotency_key": action["idempotency_key"],
                               "error": action["error"]})

    @staticmethod
    def _outcome(row: dict, replayed: bool = False) -> ActionOutcome:
        return ActionOutcome(proposal_id=row["proposal_id"], action_id=row["id"],
                             action_type=row["action_type"], status=row["status"],
                             result=row["result"], error=row["error"], replayed=replayed)


async def unauthorised_actions(conn) -> list[dict[str, Any]]:
    """Actions the database cannot match to an allow decision or approval for their exact
    payload. Always empty unless someone wrote to support.actions around the executor and its
    trigger; the nightly integrity check reports any it finds."""
    cur = await conn.execute(
        "SELECT id, ticket_id, action_type, status, authorised_by, created_at "
        "FROM support.unauthorised_actions ORDER BY id")
    return list(await cur.fetchall())
