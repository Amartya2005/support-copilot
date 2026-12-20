"""The case graph's shape. Edges are fixed or chosen by plain functions over the state:
a model never decides where the case goes next.

    load_case → triage → customer_context → retrieve → resolve → grounding_check
        → policy_check → execute → respond          (every action allowed: auto-resolved)
                       → save_draft                 (no action proposed: a person reviews)
                       → request_approval → await_approval ⏸ → review_approvals
                              ↑                                    │ pending: wait again
                              └───────────── await_approval ←──────┤
                                                                   → execute → respond
                                                                   → execute → save_draft (an approver edited)
    any step with an escalation → escalate          (deny, rejected, expired, failure, ...)

Node names are part of the checkpoint format: a paused run is tied to them, so never rename
a node while runs may be waiting on it (see the design's LangGraph caution).
"""

from __future__ import annotations

from collections.abc import Callable

from langgraph.graph import END, START, StateGraph

from copilot.graph.nodes import CaseNodes
from copilot.graph.state import CaseState
from copilot.llm.config import AutoResolutionConfig

NODES = ("load_case", "triage", "customer_context", "retrieve", "resolve", "grounding_check",
         "policy_check", "request_approval", "await_approval", "review_approvals", "execute",
         "respond", "save_draft", "escalate")


def _unless_escalated(next_node: str) -> Callable[[CaseState], str]:
    def route(state: CaseState) -> str:
        return "escalate" if state.escalation else next_node
    route.__name__ = f"to_{next_node}"
    return route


def after_grounding(state: CaseState) -> str:
    if state.escalation:
        return "escalate"
    if state.grounding is not None and state.grounding.passed:
        return "policy_check"
    return "resolve"   # failed, attempts left: redraft with the checker's reasons


def after_policy(auto: AutoResolutionConfig) -> Callable[[CaseState], str]:
    def route(state: CaseState) -> str:
        if state.escalation:
            return "escalate"
        if not auto.enabled:
            return "save_draft"
        if any(p.outcome == "needs_approval" for p in state.proposals):
            return "request_approval"
        if state.proposals:
            return "execute"   # policy allowed every proposal
        return "respond" if auto.informational_replies else "save_draft"
    route.__name__ = "after_policy"
    return route


def after_review(state: CaseState) -> str:
    if state.escalation:
        return "escalate"
    if state.approvals_pending:
        return "await_approval"
    return "execute"


def after_execute(state: CaseState) -> str:
    if state.escalation:
        return "escalate"
    # An approver changed an action: it ran, but the drafted reply no longer matches it.
    return "save_draft" if state.reply_needs_review else "respond"


def build_graph(nodes: CaseNodes, checkpointer=None):
    g = StateGraph(CaseState)
    for name in NODES:
        g.add_node(name, getattr(nodes, name))
    g.add_edge(START, "load_case")
    g.add_edge("load_case", "triage")
    for node, nxt in (("triage", "customer_context"), ("customer_context", "retrieve"),
                      ("retrieve", "resolve"), ("resolve", "grounding_check")):
        g.add_conditional_edges(node, _unless_escalated(nxt), [nxt, "escalate"])
    g.add_conditional_edges("grounding_check", after_grounding,
                            ["resolve", "policy_check", "escalate"])
    g.add_conditional_edges("policy_check", after_policy(nodes.d.routing.auto_resolution),
                            ["request_approval", "execute", "respond", "save_draft", "escalate"])
    g.add_edge("request_approval", "await_approval")
    g.add_edge("await_approval", "review_approvals")
    g.add_conditional_edges("review_approvals", after_review, ["await_approval", "execute", "escalate"])
    g.add_conditional_edges("execute", after_execute, ["respond", "save_draft", "escalate"])
    for node in ("respond", "save_draft", "escalate"):
        g.add_edge(node, END)
    return g.compile(checkpointer=checkpointer)
