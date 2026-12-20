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
    # The issues it holds back; empty means the whole ticket.
    issue_ids: list[int] = Field(default_factory=list)


class ProposalRecord(BaseModel):
    """A stored proposal and what policy said about it."""
    id: int
    position: int
    issue_id: int | None = None
    action_type: str
    params: dict[str, Any]
    payload_hash: str
    decision_id: int
    outcome: Literal["allow", "needs_approval", "deny"]
    required_role: str | None
    reasons: list[str]
    # Set once a person approved it (the executor checks the approval itself).
    approval_id: int | None = None
    # The proposal a person's edit replaced, if this one is an edit.
    edited_from: int | None = None


class ActionRecord(BaseModel):
    proposal_id: int
    action_id: int
    action_type: str
    status: Literal["succeeded", "already_done", "failed"]
    error: str | None = None
    replayed: bool = False


class IssueResult(BaseModel):
    """What one issue's branch produced: a grounded part of the reply, or why it stopped."""
    issue: Issue
    evidence: list[Evidence] = Field(default_factory=list)
    retrieval_top_score: float | None = None
    draft: DraftOutput | None = None
    draft_model: str | None = None
    grounding: Grounding | None = None
    grounding_attempts: int = 0
    escalation: Escalation | None = None


def merge_results(old: list[IssueResult], new: list[IssueResult]) -> list[IssueResult]:
    """Parallel branches each add their issue's result; a re-run replaces it, never doubles it."""
    by_issue = {r.issue.id: r for r in old}
    by_issue.update({r.issue.id: r for r in new})
    return sorted(by_issue.values(), key=lambda r: r.issue.position)


class IssueWork(BaseModel):
    """The state of one issue's branch (milestone 5): it sees the ticket and the customer's
    records, and works on its own issue only."""
    ticket_id: int
    run_id: int
    ticket: dict[str, Any] | None = None
    customer_text: str = ""
    issue: Issue
    issue_count: int = 1
    context: CustomerContext | None = None
    evidence: list[Evidence] = Field(default_factory=list)
    retrieval_top_score: float | None = None
    draft: DraftOutput | None = None
    draft_model: str | None = None
    grounding: Grounding | None = None
    grounding_attempts: int = 0
    escalation: Escalation | None = None
    results: Annotated[list[IssueResult], merge_results] = Field(default_factory=list)
    route: Annotated[list[str], operator.add] = Field(default_factory=list)


class IssueOut(BaseModel):
    """What a branch hands back to the case."""
    results: Annotated[list[IssueResult], merge_results] = Field(default_factory=list)
    route: Annotated[list[str], operator.add] = Field(default_factory=list)


class CaseState(BaseModel):
    ticket_id: int
    run_id: int
    ticket: dict[str, Any] | None = None
    customer_text: str = ""
    issues: list[Issue] = Field(default_factory=list)
    knn: KnnVote | None = None
    context: CustomerContext | None = None
    # One result per issue, from the parallel branches (milestone 5).
    results: Annotated[list[IssueResult], merge_results] = Field(default_factory=list)
    # The joined view of the issues still being worked: every part's evidence, one reply made
    # of the grounded parts, and every proposal with the issue it belongs to.
    evidence: list[Evidence] = Field(default_factory=list)
    retrieval_top_score: float | None = None
    draft: DraftOutput | None = None
    draft_model: str | None = None
    grounding: Grounding | None = None
    grounding_attempts: int = 0
    proposal_issue_ids: list[int] = Field(default_factory=list)
    proposals: list[ProposalRecord] = Field(default_factory=list)
    actions: list[ActionRecord] = Field(default_factory=list)
    # Approvals (milestone 4): still waiting on a person, and whether a person changed an
    # action, in which case the drafted reply no longer matches and a person sends it.
    approvals_pending: bool = False
    reply_needs_review: bool = False
    approval_notes: list[str] = Field(default_factory=list)
    escalation: Escalation | None = None
    # Issues that went to a person while the others carry on: allowed actions for the others
    # still run, then the whole case is handed over with one brief.
    held: Escalation | None = None
    outcome: Literal["draft_ready", "escalated", "resolved"] | None = None
    route: Annotated[list[str], operator.add] = Field(default_factory=list)


class CaseBrief(BaseModel):
    """What the receiving team reads first when a case is escalated."""
    summary: str = Field(max_length=800, description="Two or three sentences: who, what, why it is here.")
    customer_request: str = Field(max_length=400, description="What the customer is asking for.")
    findings: list[str] = Field(default_factory=list, max_length=8,
                                description="Facts found in the records and evidence.")
    actions_taken: list[str] = Field(default_factory=list, max_length=8,
                                     description="What the copilot already did or proposed, and the outcome.")
    needed_from_team: str = Field(max_length=400, description="The decision or work this team must do.")
    suggested_next_step: str = Field(max_length=400)
