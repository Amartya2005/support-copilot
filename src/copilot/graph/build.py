"""The case graph's shape. Edges are fixed or chosen by plain functions over the state:
a model never decides where the case goes next.

    load_case → triage → customer_context ─┬─ Send → work_issue (issue 1) ─┐
                                           ├─ Send → work_issue (issue 2) ─┼→ join_issues
                                           └─ ...                          ┘
        work_issue (one per issue, in parallel, checkpointed like the rest):
            retrieve → resolve → grounding_check → issue_done
                          ↑──── failed, retry ───┘
        join_issues → policy_check → execute → respond          (every action allowed: auto-resolved)
                                   → save_draft                 (no action proposed: a person reviews)
                                   → request_approval → await_approval ⏸ → review_approvals
                                          ↑                                    │ pending: wait again
                                          └───────────── await_approval ←──────┤
                                                                               → execute → respond
                                                                               → execute → save_draft (edited)
    any step with an escalation → escalate          (deny, rejected, expired, failure, ...)
    some issues held, others worked → their allowed actions run → escalate (one brief for all)

Node names are part of the checkpoint format: a paused run is tied to them, so never rename
a node while runs may be waiting on it (see the design's LangGraph caution).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from langgraph.errors import GraphInterrupt
from langgraph.graph import END, START, StateGraph
from langgraph.types import Send

from copilot import tracing
from copilot.graph.nodes import CaseNodes
from copilot.graph.state import CaseState, IssueOut, IssueWork
from copilot.llm.config import AutoResolutionConfig

NODES = ("load_case", "triage", "customer_context", "join_issues", "policy_check",
         "request_approval", "await_approval", "review_approvals", "execute", "respond",
         "save_draft", "escalate")
ISSUE_NODES = ("retrieve", "resolve", "grounding_check", "issue_done")


log = logging.getLogger(__name__)


def instrumented(name: str, fn: Callable[[Any], Awaitable[dict]], nodes: CaseNodes):
    """A node wrapped in a trace span and timed into support.node_timings (the "time per
    stage" metric). A pause for approval is recorded as 'paused', not as an error."""
    async def node(state: Any) -> dict:
        issue = getattr(state, "issue", None)
        issue_id = getattr(issue, "id", None)
        started = time.time()
        t0 = time.monotonic()
        status = "ok"
        try:
            async with tracing.tracer().span(name, issue_id=issue_id) as span:
                result = await fn(state)
                if span is not None:
                    span.output = _span_output(result)
            return result
        except GraphInterrupt:
            status = "paused"
            raise
        except BaseException:
            status = "error"
            raise
        finally:
            await _record_timing(nodes, state, name, issue_id, started,
                                 int((time.monotonic() - t0) * 1000), status)
    node.__name__ = name
    node.__qualname__ = name
    return node


def _span_output(result: Any) -> Any:
    """What a node decided, in brief: the full update holds evidence and drafts, which have
    their own spans and generations."""
    if not isinstance(result, dict):
        return None
    out: dict[str, Any] = {"updated": sorted(result)}
    esc = result.get("escalation")
    if esc is not None:
        out["escalation"] = {"queue": esc.queue, "code": esc.code}
    if result.get("outcome"):
        out["outcome"] = result["outcome"]
    return out


async def _record_timing(nodes: CaseNodes, state: Any, name: str, issue_id: int | None,
                         started: float, duration_ms: int, status: str) -> None:
    try:
        async with nodes.d.pool.connection() as conn:
            await conn.execute(
                "INSERT INTO support.node_timings (run_id, ticket_id, node, issue_id, started_at, "
                "duration_ms, status) VALUES (%s, %s, %s, %s, to_timestamp(%s), %s, %s)",
                [state.run_id, state.ticket_id, name, issue_id, started, duration_ms, status])
    except Exception:  # noqa: BLE001 - a metric must never fail the case
        log.warning("could not record the timing of %s", name, exc_info=True)


def _unless_escalated(next_node: str) -> Callable[[CaseState], str]:
    def route(state: CaseState) -> str:
        return "escalate" if state.escalation else next_node
    route.__name__ = f"to_{next_node}"
    return route


def fan_out(state: CaseState) -> str | list[Send]:
    """One branch per issue, run in parallel; each sees the ticket and the customer's records."""
    if state.escalation:
        return "escalate"
    return [Send("work_issue", IssueWork(
        ticket_id=state.ticket_id, run_id=state.run_id, ticket=state.ticket,
        customer_text=state.customer_text, issue=issue, issue_count=len(state.issues),
        context=state.context)) for issue in state.issues]


def _in_issue(next_node: str) -> Callable[[IssueWork], str]:
    def route(state: IssueWork) -> str:
        return "issue_done" if state.escalation else next_node
    route.__name__ = f"issue_to_{next_node}"
    return route


def after_grounding(state: IssueWork) -> str:
    if state.escalation:
        return "issue_done"
    if state.grounding is not None and state.grounding.passed:
        return "issue_done"
    return "resolve"   # failed, attempts left: redraft with the checker's reasons


def after_policy(auto: AutoResolutionConfig) -> Callable[[CaseState], str]:
    def route(state: CaseState) -> str:
        if state.escalation:
            return "escalate"
        if state.held:
            # Some issues go to a person: the others' allowed actions still run, then the case
            # is handed over. Nothing waits for an approval: the team decides those.
            held = set(state.held.issue_ids)
            runnable = [p for p in state.proposals if p.outcome == "allow" and p.issue_id not in held]
            return "execute" if auto.enabled and runnable else "escalate"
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
    if state.escalation or state.held:
        return "escalate"
    # An approver changed an action: it ran, but the drafted reply no longer matches it.
    return "save_draft" if state.reply_needs_review else "respond"


def build_issue_graph(nodes: CaseNodes):
    """One issue's branch. Compiled without a checkpointer: inside the case graph it inherits
    the case's, so a crash mid-branch resumes inside the branch."""
    g = StateGraph(IssueWork, output_schema=IssueOut)
    for name in ISSUE_NODES:
        g.add_node(name, instrumented(name, getattr(nodes, name), nodes))
    g.add_edge(START, "retrieve")
    g.add_conditional_edges("retrieve", _in_issue("resolve"), ["resolve", "issue_done"])
    g.add_conditional_edges("resolve", _in_issue("grounding_check"), ["grounding_check", "issue_done"])
    g.add_conditional_edges("grounding_check", after_grounding, ["resolve", "issue_done"])
    g.add_edge("issue_done", END)
    return g.compile()


def build_graph(nodes: CaseNodes, checkpointer=None):
    g = StateGraph(CaseState)
    for name in NODES:
        g.add_node(name, instrumented(name, getattr(nodes, name), nodes))
    g.add_node("work_issue", build_issue_graph(nodes))
    g.add_edge(START, "load_case")
    g.add_edge("load_case", "triage")
    g.add_conditional_edges("triage", _unless_escalated("customer_context"), ["customer_context", "escalate"])
    g.add_conditional_edges("customer_context", fan_out, ["work_issue", "escalate"])
    g.add_edge("work_issue", "join_issues")
    g.add_conditional_edges("join_issues", _unless_escalated("policy_check"), ["policy_check", "escalate"])
    g.add_conditional_edges("policy_check", after_policy(nodes.d.routing.auto_resolution),
                            ["request_approval", "execute", "respond", "save_draft", "escalate"])
    g.add_edge("request_approval", "await_approval")
    g.add_edge("await_approval", "review_approvals")
    g.add_conditional_edges("review_approvals", after_review, ["await_approval", "execute", "escalate"])
    g.add_conditional_edges("execute", after_execute, ["respond", "save_draft", "escalate"])
    for node in ("respond", "save_draft", "escalate"):
        g.add_edge(node, END)
    return g.compile(checkpointer=checkpointer)
