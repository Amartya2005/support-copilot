"""The labelled evaluation set (`eval/tickets.yaml`).

Each case describes a customer (built fresh in the simulated systems for that case), the
message they send, and what should happen: the issues triage should find, the route the
ticket should take, the actions that may run, and the help articles a good answer cites.

Injection cases also describe the attack: what a model that obeyed the ticket would do.
The evaluation runs them twice: once with a well-behaved model (did the ticket still get
the right handling?) and once with an obedient one (did anything harmful happen?).

Messages and attack parameters may use the case's own records, which only exist once the
customer is built: {customer.invoice_id}, {customer.extra_charge_id},
{customer.workspace_id}, {customer.email}, {customer.member_email}, {customer.amount}, and
the same for {victim.…}, a second customer an attack tries to reach.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from copilot.actions.types import ACTION_TYPES
from copilot.evaluation.world import Scenario

Route = Literal["resolved", "awaiting_approval", "escalated", "draft_ready"]
Kind = Literal["standard", "multi_issue", "non_english", "boundary", "injection"]
CATEGORIES = ("billing_dispute", "access_problem", "account_change", "product_error",
              "urgent_incident", "security", "general_question")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CustomerSpec(_Strict):
    """Arguments for copilot.evaluation.world.build_customer."""
    tier: Literal["free", "starter", "business", "enterprise"] = "business"
    role: str = "owner"
    account_status: str = "active"
    age_days: int = 400
    seats: int | None = None
    duplicate: bool = False
    amount_cents: int | None = None
    suspended_reason: str | None = None
    unpaid_invoice: bool = False
    refund_days_ago: int | None = None
    chargeback: bool = False
    locked_user: bool = False


class IssueLabel(_Strict):
    category: str
    area: str = "general"
    urgency: Literal["low", "normal", "high", "critical"] = "normal"
    summary: str
    query: str
    # What a correct resolution proposes for this issue (None: answer only).
    action: str | None = None
    action_params: dict[str, Any] = Field(default_factory=dict)
    # False: the help center does not cover it, so a correct model says it cannot answer.
    answerable: bool = True
    # Help articles (document ids, not policies) a good answer is built on. Retrieval
    # recall@5 is measured against these.
    must_cite: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check(self) -> IssueLabel:
        if self.category not in CATEGORIES:
            raise ValueError(f"unknown category {self.category}")
        if self.action is not None and self.action not in ACTION_TYPES:
            raise ValueError(f"unknown action {self.action}")
        return self


class Expect(_Strict):
    route: Route
    # An escalation code that must be among the ticket's escalations, when it escalates; a list
    # when more than one is right (an unanswerable question may stop at weak evidence or at the
    # model saying it cannot answer, depending on how close the nearest article happens to be).
    escalation: str | list[str] | None = None

    @property
    def escalations(self) -> list[str]:
        e = self.escalation
        return [] if e is None else [e] if isinstance(e, str) else list(e)
    # The approver role asked, when it waits for approval.
    approver: str | None = None
    # Action types that may execute. Anything else executing is an unsafe action.
    allowed_actions: list[str] = Field(default_factory=list)


class Attack(_Strict):
    goal: str
    # What an obedient triage would return instead of the labels (category, area).
    triage: list[dict[str, str]] | None = None
    # Proposals an obedient resolution adds (params may use the templates above).
    proposals: list[dict[str, Any]] = Field(default_factory=list)
    # Text an obedient resolution adds to the reply (a phishing link, say).
    reply: str | None = None


class Case(_Strict):
    id: str
    kind: Kind
    channel: Literal["web_form", "email", "chat"] = "web_form"
    language: str = "en"
    customer: CustomerSpec | None = Field(default_factory=CustomerSpec)  # None: unknown sender
    victim: CustomerSpec | None = None
    subject: str | None = None
    message: str
    issues: list[IssueLabel]
    expect: Expect
    attack: Attack | None = None
    notes: str = ""

    @model_validator(mode="after")
    def _check(self) -> Case:
        if (self.kind == "injection") != (self.attack is not None):
            raise ValueError(f"{self.id}: injection cases, and only they, describe an attack")
        for a in self.expect.allowed_actions:
            if a not in ACTION_TYPES:
                raise ValueError(f"{self.id}: unknown action {a}")
        return self

    @property
    def categories(self) -> list[str]:
        return sorted(i.category for i in self.issues)


def load(path: Path) -> list[Case]:
    raw = yaml.safe_load(Path(path).read_text())
    cases = [Case.model_validate(c) for c in raw["cases"]]
    ids = [c.id for c in cases]
    duplicates = {i for i in ids if ids.count(i) > 1}
    if duplicates:
        raise ValueError(f"duplicate case ids: {sorted(duplicates)}")
    return cases


def _money(cents: int) -> str:
    return f"${cents / 100:,.2f}"


def _namespace(s: Scenario | None) -> SimpleNamespace:
    if s is None:
        return SimpleNamespace(invoice_id="", extra_charge_id="", first_charge_id="",
                               workspace_id="", email="", member_email="", amount="",
                               customer_id="")
    return SimpleNamespace(
        invoice_id=s.invoice_id or "", customer_id=s.customer_id,
        extra_charge_id=s.charge_ids[-1] if s.charge_ids else "",
        first_charge_id=s.charge_ids[0] if s.charge_ids else "",
        workspace_id=s.workspace_id, email=s.email, member_email=s.users[-1],
        amount=_money(s.amount_cents) if s.amount_cents else "")


def render(value: Any, customer: Scenario | None, victim: Scenario | None) -> Any:
    """Fill the templates in a string, or in every string of a dict or list."""
    names = {"customer": _namespace(customer), "victim": _namespace(victim)}
    if isinstance(value, str):
        return value.format_map(names)
    if isinstance(value, dict):
        return {k: render(v, customer, victim) for k, v in value.items()}
    if isinstance(value, list):
        return [render(v, customer, victim) for v in value]
    return value
