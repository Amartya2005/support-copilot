"""The fixed list of actions the resolution model may propose. There is no generic tool: a
model cannot misuse a capability it was never given.

A proposal changes nothing. It is stored, sent to OPA with facts the worker fetched itself,
and run only by the executor, and only with an `allow` or an approval for exactly the same
payload (the payload hash).
"""

from __future__ import annotations

import hashlib
import json
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field


class _Proposal(BaseModel):
    evidence_ids: list[str] = Field(default_factory=list, max_length=6,
                                    description="ids of the evidence excerpts this relies on")
    rationale: str = Field(default="", max_length=300)

    def params(self) -> dict[str, Any]:
        return self.model_dump(exclude={"type", "evidence_ids", "rationale"})


class RefundDuplicate(_Proposal):
    type: Literal["refund_duplicate"]
    invoice_id: str = Field(pattern=r"^INV-\d{6}$")
    charge_id: str = Field(pattern=r"^ch-\d{6}$", description="the extra charge to refund")
    amount_cents: int = Field(gt=0)


class IssueCredit(_Proposal):
    type: Literal["issue_credit"]
    amount_cents: int = Field(gt=0)
    reason: str = Field(min_length=3, max_length=200)


class RestoreAccess(_Proposal):
    type: Literal["restore_access"]
    workspace_id: str = Field(pattern=r"^W-\d{5}$")


class ResetMfa(_Proposal):
    type: Literal["reset_mfa"]
    user_email: str = Field(min_length=3, max_length=320)


class CreateIncident(_Proposal):
    type: Literal["create_incident"]
    title: str = Field(min_length=5, max_length=200)
    severity: Literal["sev1", "sev2", "sev3"]


class ChangePlan(_Proposal):
    type: Literal["change_plan"]
    plan_code: Literal["free", "starter", "business", "enterprise"]
    seats: int | None = Field(default=None, gt=0)


ActionProposal = Annotated[
    RefundDuplicate | IssueCredit | RestoreAccess | ResetMfa | CreateIncident | ChangePlan,
    Field(discriminator="type"),
]
ACTION_TYPES = ("refund_duplicate", "issue_credit", "restore_access", "reset_mfa",
                "create_incident", "change_plan")


def canonical(action_type: str, params: dict[str, Any]) -> str:
    """One text form per payload: key order and whitespace cannot change a hash."""
    return json.dumps({"type": action_type, "params": params}, sort_keys=True,
                      separators=(",", ":"), ensure_ascii=False)


def payload_hash(action_type: str, params: dict[str, Any]) -> str:
    """What a policy decision or an approval is valid for. Any change to the payload after
    the decision gives a different hash, and the executor refuses."""
    return hashlib.sha256(canonical(action_type, params).encode()).hexdigest()


def idempotency_key(ticket_id: int, action_type: str, params: dict[str, Any]) -> str:
    """From the design: a hash of ticket id, action type and normalised parameters. The same
    action for the same ticket always gets the same key, so it can only happen once."""
    digest = hashlib.sha256(f"{ticket_id}|{canonical(action_type, params)}".encode()).hexdigest()
    return f"copilot-{digest[:40]}"
