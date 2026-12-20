"""CaseState: the one typed state every node of the case graph reads and writes.

LangGraph checkpoints it to Postgres after every node, so a run survives a crash and can be
inspected or replayed.
"""

from __future__ import annotations

import operator
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field

from copilot.actions.types import ActionProposal
from copilot.kb.search import Evidence

Category = Literal["billing_dispute", "access_problem", "account_change", "product_error",
                   "urgent_incident", "security", "general_question"]
ProductArea = Literal["billing", "access", "dashboard", "integrations", "exports", "account",
                      "incidents", "general"]
Urgency = Literal["low", "normal", "high", "critical"]

URGENCY_TO_PRIORITY = {"low": "low", "normal": "normal", "high": "high", "critical": "urgent"}
PRIORITY_ORDER = ["low", "normal", "high", "urgent"]


# Model outputs ---------------------------------------------------------------------------

class TriageIssue(BaseModel):
    category: Category
    product_area: ProductArea
    urgency: Urgency
    summary: str = Field(min_length=3, max_length=300)
    search_query: str = Field(min_length=3, max_length=300)


class TriageOutput(BaseModel):
    issues: list[TriageIssue] = Field(min_length=1, max_length=5)


class DraftOutput(BaseModel):
    reply: str = Field(min_length=20, max_length=6000)
    internal_note: str = Field(default="", max_length=2000)
    cannot_answer: bool = False
    cannot_answer_reason: str | None = Field(default=None, max_length=500)
    # Typed actions only, from the fixed list. Each is checked by policy before anything runs.
    proposals: list[ActionProposal] = Field(default_factory=list, max_length=3)


# Graph state -----------------------------------------------------------------------------

class Issue(TriageIssue):
    id: int
    position: int


class KnnVote(BaseModel):
    category: str | None
    share: float
    neighbours: list[str]


class CustomerContext(BaseModel):
    customer_id: str | None
    customer: dict[str, Any] | None = None
    subscription: dict[str, Any] | None = None
    invoices: list[dict[str, Any]] = Field(default_factory=list)
    refunds: list[dict[str, Any]] = Field(default_factory=list)
    chargebacks: list[dict[str, Any]] = Field(default_factory=list)
    workspaces: list[dict[str, Any]] = Field(default_factory=list)
    prior_tickets: list[dict[str, Any]] = Field(default_factory=list)
    # system -> reason, for every company system that could not be reached
    unavailable: dict[str, str] = Field(default_factory=dict)


class Grounding(BaseModel):
    passed: bool
    reasons: list[str]
    citations: list[str]


class Escalation(BaseModel):
    queue: str            # security | triage | billing ...
    code: str             # machine-readable reason, counted on the dashboard
    reason: str           # for the person who picks it up
    node: str


class ProposalRecord(BaseModel):
    """A stored proposal and what policy said about it."""
    id: int
    position: int
    action_type: str
    params: dict[str, Any]
    payload_hash: str
    decision_id: int
    outcome: Literal["allow", "needs_approval", "deny"]
    required_role: str | None
    reasons: list[str]


class ActionRecord(BaseModel):
    proposal_id: int
    action_id: int
    action_type: str
    status: Literal["succeeded", "already_done", "failed"]
    error: str | None = None
    replayed: bool = False


class CaseState(BaseModel):
    ticket_id: int
    run_id: int
    ticket: dict[str, Any] | None = None
    customer_text: str = ""
    issues: list[Issue] = Field(default_factory=list)
    knn: KnnVote | None = None
    context: CustomerContext | None = None
    evidence: list[Evidence] = Field(default_factory=list)
    retrieval_top_score: float | None = None
    draft: DraftOutput | None = None
    draft_model: str | None = None
    grounding: Grounding | None = None
    grounding_attempts: int = 0
    proposals: list[ProposalRecord] = Field(default_factory=list)
    actions: list[ActionRecord] = Field(default_factory=list)
    escalation: Escalation | None = None
    outcome: Literal["draft_ready", "escalated", "resolved"] | None = None
    route: Annotated[list[str], operator.add] = Field(default_factory=list)
