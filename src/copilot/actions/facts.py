"""The facts OPA decides on, built by code from the company systems.

Nothing here comes from the ticket text or from the model: tier and account status come
from the CRM, refunds and chargebacks from billing, the charge, workspace, user or plan the
proposal points at is looked up among *this customer's* records. A proposal that names
another customer's invoice therefore simply finds nothing, and policy denies it.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from copilot.actions.types import (
    ChangePlan,
    RefundDuplicate,
    ResetMfa,
    RestoreAccess,
    _Proposal,
)
from copilot.adapters import Adapters
from copilot.graph.state import CustomerContext, Issue


def _when(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _days(since: Any, now: datetime) -> int | None:
    when = _when(since)
    return None if when is None else (now - when).days


async def policy_input(proposal: _Proposal, *, ticket: dict, issue: Issue,
                       context: CustomerContext | None, retrieved: set[str],
                       adapters: Adapters, now: datetime | None = None,
                       proposed_by: str = "model") -> dict[str, Any]:
    """The facts OPA decides on. `proposed_by` is "person" only for an approver's edit, set by
    the graph's edit path; nothing a model or a ticket says can set it."""
    now = now or datetime.now(UTC)
    context = context or CustomerContext(customer_id=None)
    customer = context.customer or {}
    contact_email = (ticket.get("contact_email") or "").lower()
    requester = next((c for c in customer.get("contacts", [])
                      if c.get("email", "").lower() == contact_email), None)
    refund_days = [d for d in (_days(r.get("created_at"), now) for r in context.refunds) if d is not None]

    facts: dict[str, Any] = {
        "action": {"type": proposal.type, "params": proposal.params(), "proposed_by": proposed_by},
        "ticket": {"id": ticket.get("id"), "category": issue.category, "channel": ticket.get("channel")},
        "customer": {
            "identified": bool(customer),
            "id": customer.get("id"),
            "tier": customer.get("tier"),
            "account_status": customer.get("account_status"),
            "account_age_days": _days(customer.get("created_at"), now) if customer else None,
        },
        "requester": {"role": requester.get("role") if requester else None},
        "billing": {
            "open_chargebacks": sum(1 for c in context.chargebacks if c.get("status") == "open"),
            "days_since_last_refund": min(refund_days) if refund_days else None,
            "unpaid_invoices": sum(1 for i in context.invoices if i.get("status") in ("open", "failed")),
        },
        "evidence": {
            "cited": len(proposal.evidence_ids),
            "not_retrieved": sorted(set(proposal.evidence_ids) - retrieved),
        },
        "target": await _target(proposal, context, adapters),
    }
    return facts


async def _target(proposal: _Proposal, context: CustomerContext, adapters: Adapters) -> dict[str, Any]:
    if isinstance(proposal, RefundDuplicate):
        return _refund_target(proposal, context)
    if isinstance(proposal, RestoreAccess):
        ws = next((w for w in context.workspaces if w.get("id") == proposal.workspace_id), None)
        if ws is None:
            return {"found": False}
        return {"found": True, "status": ws.get("status"), "suspended_reason": ws.get("suspended_reason")}
    if isinstance(proposal, ResetMfa):
        if not context.customer_id:
            return {"found": False}
        users = await adapters.entitlements.users(context.customer_id)
        user = next((u for u in users if u.get("email", "").lower() == proposal.user_email.lower()), None)
        return {"found": user is not None, "status": user.get("status") if user else None}
    if isinstance(proposal, ChangePlan):
        sub = context.subscription
        if not sub:
            return {"subscription_found": False, "plan_found": False}
        plan = next((p for p in await adapters.subs.plans() if p.get("code") == proposal.plan_code), None)
        return {
            "subscription_found": True,
            "plan_found": plan is not None,
            "current_plan": sub.get("plan_code"),
            "current_seats": sub.get("seats"),
            "target_seats": proposal.seats or sub.get("seats"),
            "target_min_seats": plan.get("min_seats") if plan else None,
        }
    return {}


def _refund_target(p: RefundDuplicate, context: CustomerContext) -> dict[str, Any]:
    invoice = next((i for i in context.invoices if i.get("id") == p.invoice_id), None)
    charges = invoice.get("charges", []) if invoice else []
    charge = next((c for c in charges if c.get("id") == p.charge_id), None)
    if charge is None:
        return {"found": False}
    earliest = datetime.min.replace(tzinfo=UTC)
    succeeded = sorted((c for c in charges if c.get("status") == "succeeded"),
                       key=lambda c: (_when(c.get("created_at")) or earliest, c["id"]))
    refunded = sum(r.get("amount_cents", 0) for r in context.refunds if r.get("charge_id") == charge["id"])
    return {
        "found": True,
        "charge_status": charge.get("status"),
        "succeeded_charges_on_invoice": len(succeeded),
        # The first successful charge paid the invoice; any later one is the duplicate.
        "is_extra_charge": charge.get("status") == "succeeded" and bool(succeeded)
                           and succeeded[0]["id"] != charge["id"],
        "refunded_cents": refunded,
        "refundable_cents": max(charge.get("amount_cents", 0) - refunded, 0),
    }
