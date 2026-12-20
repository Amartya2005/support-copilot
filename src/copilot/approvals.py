"""Approvals: the human gate for actions policy says need a person.

A case run that needs approval pauses on LangGraph's interrupt(); the pause is a checkpoint
in Postgres, so it can wait for days. People decide here; each decision is stored, audited
and followed by a `resume_ticket` job in the same transaction, which wakes the paused run.

Rules enforced on every decision:
  * only someone holding the approval's required role may decide it;
  * nobody decides an approval they requested (an edit's re-approval goes to someone else);
  * an expired or already decided approval cannot be decided;
  * an edit is a new proposal: the graph sends it back through OPA, so nobody can approve
    more than policy lets their role approve.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from copilot import audit, tracing
from copilot.actions.types import ActionProposal
from copilot.auth import Staff
from copilot.queue import defer_in_transaction

Decision = Literal["approve", "reject", "edit"]
_STATUS = {"approve": "approved", "reject": "rejected", "edit": "edited"}
_EVENT = {"approve": "approved", "reject": "rejected", "edit": "edited"}
_PROPOSAL = TypeAdapter(ActionProposal)


class DecisionIn(BaseModel):
    decision: Decision
    params: dict[str, Any] | None = None     # edit: the changed fields (e.g. amount_cents)
    comment: str | None = Field(default=None, max_length=2000)


class DecisionRefused(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def edited_params(action_type: str, original: dict[str, Any], changes: dict[str, Any]) -> dict[str, Any]:
    """Apply an approver's changes and validate the result as the same typed action."""
    merged = {**original, **changes}
    try:
        proposal = _PROPOSAL.validate_python(
            {"type": action_type, **merged, "evidence_ids": [], "rationale": "approver edit"})
    except ValidationError as exc:
        raise DecisionRefused(422, f"the edited action is not valid: {exc.errors()[0]['msg']}") from exc
    if proposal.type != action_type:
        raise DecisionRefused(422, "an edit cannot change the action type")
    params = proposal.params()
    if params == original:
        raise DecisionRefused(422, "the edit changes nothing; approve it instead")
    return params


async def decide(conn: AsyncConnection, approval_id: int, staff: Staff, body: DecisionIn, *,
                 queue: str = "tickets") -> dict[str, Any]:
    """Record one decision and wake the paused run. The caller owns the transaction."""
    cur = await conn.execute(
        "SELECT a.*, p.action_type, p.params, t.ref FROM support.approvals a "
        "JOIN support.proposals p ON p.id = a.proposal_id JOIN support.tickets t ON t.id = a.ticket_id "
        "WHERE a.id = %s FOR UPDATE OF a", [approval_id])
    approval = await cur.fetchone()
    if approval is None:
        raise DecisionRefused(404, "approval not found")
    if approval["required_role"] not in staff.roles:
        raise DecisionRefused(403, f"this approval needs the {approval['required_role']} role")
    if approval["status"] != "pending":
        raise DecisionRefused(409, f"this approval was already {approval['status']}")
    cur = await conn.execute("SELECT now() >= %s AS expired", [approval["expires_at"]])
    if (await cur.fetchone())["expired"]:
        raise DecisionRefused(409, "this approval has expired")
    if approval["requested_by"].lower() == staff.email.lower():
        raise DecisionRefused(403, "you requested this action, so someone else must decide it")
    if body.decision == "reject" and not (body.comment or "").strip():
        raise DecisionRefused(422, "say why you are rejecting it: the comment is required")
    if body.decision != "edit" and body.params:
        raise DecisionRefused(422, "params are only accepted with an edit")
    params = None
    if body.decision == "edit":
        if not body.params:
            raise DecisionRefused(422, "an edit needs the changed params")
        params = edited_params(approval["action_type"], approval["params"], body.params)

    cur = await conn.execute(
        "UPDATE support.approvals SET status = %s, decided_by = %s, decided_at = now(), "
        "edited_params = %s, comment = %s WHERE id = %s RETURNING *",
        [_STATUS[body.decision], staff.email, Jsonb(params) if params else None, body.comment,
         approval_id])
    row = await cur.fetchone()
    await audit.record(conn, ticket_id=approval["ticket_id"], actor_type="person", actor_id=staff.email,
                       event_type=_EVENT[body.decision], payload={
                           "approval_id": approval_id, "proposal_id": approval["proposal_id"],
                           "action_type": approval["action_type"], "role": approval["required_role"],
                           "payload_hash": approval["payload_hash"], "edited_params": params,
                           "comment": body.comment})
    await _score_verdict(conn, approval, staff, body)
    await enqueue_resume(conn, approval["ticket_id"], queue=queue)
    return row


async def _score_verdict(conn: AsyncConnection, approval: dict, staff: Staff, body: DecisionIn) -> None:
    """The verdict, as a score on the paused run's trace (when tracing is on)."""
    t = tracing.tracer()
    if not t.enabled:
        return
    cur = await conn.execute(
        "SELECT trace_id FROM support.case_runs WHERE ticket_id = %s AND trace_id IS NOT NULL "
        "ORDER BY id DESC LIMIT 1", [approval["ticket_id"]])
    run = await cur.fetchone()
    if run is None:
        return
    t.score("approval_verdict", _STATUS[body.decision], data_type="CATEGORICAL",
            trace_id=run["trace_id"], comment=body.comment,
            metadata={"approval_id": approval["id"], "action_type": approval["action_type"],
                      "role": approval["required_role"]})


async def enqueue_resume(conn: AsyncConnection, ticket_id: int, *, queue: str = "tickets") -> None:
    await defer_in_transaction(conn, "resume_ticket", {"ticket_id": ticket_id}, queue=queue,
                               lock=f"ticket:{ticket_id}", queueing_lock=f"resume:{ticket_id}")


async def expire_due(conn: AsyncConnection, *, escalation_role: str, window_minutes: int,
                     queue: str = "tickets") -> dict[str, list[int]]:
    """Expire unanswered approvals. A first expiry asks the escalation tier (a manager)
    instead; when that expires too, the paused run is woken and escalates the ticket."""
    cur = await conn.execute(
        "SELECT * FROM support.approvals WHERE status = 'pending' AND expires_at <= now() "
        "ORDER BY id FOR UPDATE SKIP LOCKED")
    expired, reassigned, woken = [], [], []
    for a in await cur.fetchall():
        await conn.execute("UPDATE support.approvals SET status = 'expired', decided_by = 'sla-timer', "
                           "decided_at = now() WHERE id = %s", [a["id"]])
        expired.append(a["id"])
        payload: dict[str, Any] = {"approval_id": a["id"], "proposal_id": a["proposal_id"],
                                   "role": a["required_role"]}
        if a["escalated_from"] is None and a["required_role"] != escalation_role:
            cur2 = await conn.execute(
                "INSERT INTO support.approvals (proposal_id, ticket_id, run_id, required_role, payload_hash, "
                "requested_by, expires_at, escalated_from) VALUES (%s, %s, %s, %s, %s, %s, "
                "now() + make_interval(mins => %s), %s) RETURNING id",
                [a["proposal_id"], a["ticket_id"], a["run_id"], escalation_role, a["payload_hash"],
                 a["requested_by"], window_minutes, a["id"]])
            new_id = (await cur2.fetchone())["id"]
            reassigned.append(new_id)
            payload |= {"reassigned_to": escalation_role, "new_approval_id": new_id}
            await conn.execute("UPDATE support.tickets SET queue = %s, updated_at = now() WHERE id = %s",
                               [escalation_role, a["ticket_id"]])
        else:
            woken.append(a["ticket_id"])
            await enqueue_resume(conn, a["ticket_id"], queue=queue)
        await audit.record(conn, ticket_id=a["ticket_id"], actor_type="system", actor_id="sla-timer",
                           event_type="approval_expired", payload=payload)
    return {"expired": expired, "reassigned": reassigned, "woken": woken}


# Reading ---------------------------------------------------------------------------------

_CARD = """
SELECT a.id, a.status, a.required_role, a.requested_by, a.decided_by, a.decided_at, a.comment,
       a.edited_params, a.expires_at, a.created_at, a.escalated_from,
       t.id AS ticket_id, t.ref AS ticket_ref, t.subject, t.tier, t.customer_id, t.priority,
       t.sla_due_at, t.contact_email,
       p.id AS proposal_id, p.action_type, p.params, p.rationale, p.evidence_ids, p.payload_hash,
       d.outcome AS policy_outcome, d.reasons AS policy_reasons, d.input AS policy_input,
       d.policy_version,
       (SELECT body FROM support.drafts dr WHERE dr.ticket_id = t.id ORDER BY dr.id DESC LIMIT 1)
           AS draft,
       (SELECT coalesce(jsonb_agg(jsonb_build_object('id', c.id, 'title', c.title_path,
                                                     'content', c.content) ORDER BY c.id), '[]')
          FROM kb.chunks c WHERE c.id = ANY (p.evidence_ids)) AS evidence
  FROM support.approvals a
  JOIN support.tickets t ON t.id = a.ticket_id
  JOIN support.proposals p ON p.id = a.proposal_id
  LEFT JOIN LATERAL (SELECT * FROM support.policy_decisions d WHERE d.proposal_id = p.id
                      ORDER BY d.id DESC LIMIT 1) d ON true
"""


async def inbox(conn: AsyncConnection, staff: Staff, *, status: str = "pending",
                limit: int = 50) -> list[dict[str, Any]]:
    """The viewer's approvals: only roles they hold, oldest first."""
    cur = await conn.execute(
        _CARD + "WHERE a.required_role = ANY (%s) AND a.status = %s ORDER BY a.created_at, a.id LIMIT %s",
        [staff.roles, status, limit])
    return [_with_flags(r, staff) for r in await cur.fetchall()]


async def card(conn: AsyncConnection, approval_id: int, staff: Staff) -> dict[str, Any] | None:
    cur = await conn.execute(_CARD + "WHERE a.id = %s", [approval_id])
    row = await cur.fetchone()
    return _with_flags(row, staff) if row else None


def _with_flags(row: dict[str, Any], staff: Staff) -> dict[str, Any]:
    now = datetime.now(row["expires_at"].tzinfo)
    row["can_decide"] = (row["status"] == "pending" and row["required_role"] in staff.roles
                         and row["requested_by"].lower() != staff.email.lower()
                         and row["expires_at"] > now)
    return row
