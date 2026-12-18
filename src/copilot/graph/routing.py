"""The deterministic router: plain functions over the case state, so every routing condition
is exact, repeatable and unit-tested. None of them asks a model where to go next.

Order (from the design): security first, then low confidence, then grounding; per proposal
the policy outcome decides (milestone 3).

Confidence is computed, never asked for (a model's self-rated confidence is poorly
calibrated). Three signals: does triage agree with a nearest-neighbour vote over labelled
examples, how strong is the best evidence after reranking, and did grounding pass.
"""

from __future__ import annotations

from copilot.graph.state import CustomerContext, Escalation, Issue, KnnVote
from copilot.llm.config import RoutingConfig


def gate_triage(issues: list[Issue], knn: KnnVote | None, routing: RoutingConfig) -> Escalation | None:
    security = [i for i in issues if i.category == "security"]
    if security:
        rule = routing.categories.get("security")
        return Escalation(queue=(rule.escalate_to if rule and rule.escalate_to else "security"),
                          code="security",
                          reason=f"Security issue: {security[0].summary}", node="triage")
    if len(issues) > 1:
        return Escalation(queue="triage", code="multi_issue", node="triage",
                          reason=f"The ticket raises {len(issues)} separate issues; per-issue "
                                 "handling of multi-issue tickets arrives in milestone 5.")
    issue = issues[0]
    cfg = routing.confidence
    if knn and knn.category and knn.share >= cfg.knn_min_share and knn.category != issue.category:
        return Escalation(queue="triage", code="low_confidence", node="triage",
                          reason=f"Triage said {issue.category}, but the closest labelled examples "
                                 f"say {knn.category} ({knn.share:.0%} of neighbours).")
    rule = routing.categories.get(issue.category)
    if rule and rule.escalate_to:
        return Escalation(queue=rule.escalate_to, code="category_rule", node="triage",
                          reason=f"{issue.category} is always handled by {rule.escalate_to}.")
    return None


def gate_context(issue: Issue, context: CustomerContext, routing: RoutingConfig) -> Escalation | None:
    rule = routing.categories.get(issue.category)
    if rule is None:
        return None
    if rule.requires_customer and context.customer is None:
        reason = ("the CRM could not be reached" if "crm" in context.unavailable
                  else "the sender is not a contact of any customer in the CRM")
        return Escalation(queue="triage", code="customer_not_identified", node="customer_context",
                          reason=f"Account-specific question, but {reason}.")
    for system in rule.requires_systems:
        if system in context.unavailable:
            return Escalation(queue="triage", code="system_unavailable", node="customer_context",
                              reason=f"{system} system unavailable: {context.unavailable[system]}")
    return None


def gate_retrieval(top_score: float, routing: RoutingConfig) -> Escalation | None:
    floor = routing.confidence.min_evidence_score
    if top_score < floor:
        return Escalation(queue="triage", code="weak_evidence", node="retrieve",
                          reason=f"The best help-center evidence scored {top_score:.2f}, below "
                                 f"the {floor:.2f} needed to answer from it.")
    return None


def knn_vote(neighbours: list[tuple[str, str]]) -> KnnVote:
    """neighbours: (example id, category), nearest first."""
    if not neighbours:
        return KnnVote(category=None, share=0.0, neighbours=[])
    counts: dict[str, int] = {}
    for _, category in neighbours:
        counts[category] = counts.get(category, 0) + 1
    best = max(counts, key=lambda c: (counts[c], -[n[1] for n in neighbours].index(c)))
    return KnnVote(category=best, share=round(counts[best] / len(neighbours), 3),
                   neighbours=[n[0] for n in neighbours])
