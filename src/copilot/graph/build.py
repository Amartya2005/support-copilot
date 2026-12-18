"""The case graph's shape. Edges are fixed or chosen by plain functions over the state:
a model never decides where the case goes next."""

from __future__ import annotations

from collections.abc import Callable

from langgraph.graph import END, START, StateGraph

from copilot.graph.nodes import CaseNodes
from copilot.graph.state import CaseState

NODES = ("load_case", "triage", "customer_context", "retrieve", "resolve", "grounding_check",
         "save_draft", "escalate")


def _unless_escalated(next_node: str) -> Callable[[CaseState], str]:
    def route(state: CaseState) -> str:
        return "escalate" if state.escalation else next_node
    route.__name__ = f"to_{next_node}"
    return route


def after_grounding(state: CaseState) -> str:
    if state.escalation:
        return "escalate"
    if state.grounding is not None and state.grounding.passed:
        return "save_draft"
    return "resolve"   # failed, attempts left: redraft with the checker's reasons


def build_graph(nodes: CaseNodes, checkpointer=None):
    g = StateGraph(CaseState)
    for name in NODES:
        g.add_node(name, getattr(nodes, name))
    g.add_edge(START, "load_case")
    g.add_edge("load_case", "triage")
    for node, nxt in (("triage", "customer_context"), ("customer_context", "retrieve"),
                      ("retrieve", "resolve"), ("resolve", "grounding_check")):
        g.add_conditional_edges(node, _unless_escalated(nxt), [nxt, "escalate"])
    g.add_conditional_edges("grounding_check", after_grounding, ["resolve", "save_draft", "escalate"])
    g.add_edge("save_draft", END)
    g.add_edge("escalate", END)
    return g.compile(checkpointer=checkpointer)
