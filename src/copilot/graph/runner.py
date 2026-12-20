"""Runs the case graph for one ticket: one row in support.case_runs per run, one LangGraph
thread per run, checkpointed to Postgres after every node.

A run that crashes (worker killed, model server down) stays 'started'; the job's retry
resumes the same thread from its last checkpoint, so finished nodes, and their audit events
and model calls, are not repeated.

A run that needs approval pauses on interrupt() and is marked 'waiting'. A decision (or the
SLA timer) enqueues `resume_ticket`, which continues the same thread with Command(resume=...).
The pause is tied to node names: never rename a node while runs may be waiting on it, and
bump GRAPH_VERSION with any change to the graph's shape.
"""

from __future__ import annotations

import logging
from typing import Any

from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.types import Command
from pydantic import BaseModel

from copilot import audit, tracing
from copilot.graph import state as _state
from copilot.graph.build import build_graph
from copilot.graph.deps import Deps
from copilot.graph.nodes import CaseNodes
from copilot.graph.state import CaseState
from copilot.kb.search import Evidence, Retrieval

log = logging.getLogger(__name__)


def checkpoint_serde() -> JsonPlusSerializer:
    """Checkpoints rebuild only our own state models (and LangGraph's safe built-ins). A paused
    run lives in its checkpoint, so the allowlist is explicit rather than "anything"."""
    models = [m for m in vars(_state).values()
              if isinstance(m, type) and issubclass(m, BaseModel) and m.__module__ == _state.__name__]
    return JsonPlusSerializer(allowed_msgpack_modules=[*models, Evidence, Retrieval])

GRAPH_VERSION = "m5.1"
# A person owns these tickets now, or they are finished: the copilot does not touch them.
SKIP_STATUSES = {"escalated", "awaiting_approval", "resolved", "closed"}


class CaseRunner:
    def __init__(self, deps: Deps, checkpointer: Any = None) -> None:
        self.deps = deps
        self.graph = build_graph(CaseNodes(deps), checkpointer)

    async def _open_run(self, ticket_id: int) -> dict[str, Any]:
        """The open run to resume, a new run, or why the ticket is skipped."""
        async with self.deps.pool.connection() as conn, conn.transaction():
            cur = await conn.execute(
                "SELECT status FROM support.tickets WHERE id = %s FOR UPDATE", [ticket_id])
            ticket = await cur.fetchone()
            if ticket is None:
                return {"skipped": "no such ticket"}
            cur = await conn.execute(
                "SELECT id, thread_id, trace_id FROM support.case_runs "
                "WHERE ticket_id = %s AND status = 'started'", [ticket_id])
            run = await cur.fetchone()
            if run:
                return {"run_id": run["id"], "thread_id": run["thread_id"],
                        "trace_id": run["trace_id"], "resumed": True}
            if ticket["status"] in SKIP_STATUSES:
                return {"skipped": ticket["status"]}
            if ticket["status"] == "draft_ready":
                # Re-run only for a customer message that arrived after the last run started.
                cur = await conn.execute(
                    "SELECT EXISTS (SELECT 1 FROM support.messages m WHERE m.ticket_id = %(t)s "
                    "AND m.direction = 'inbound' AND m.created_at > (SELECT max(started_at) "
                    "FROM support.case_runs WHERE ticket_id = %(t)s)) AS new",
                    {"t": ticket_id})
                if not (await cur.fetchone())["new"]:
                    return {"skipped": "draft_ready, no new message"}
            cur = await conn.execute(
                "SELECT coalesce(max(run_no), 0) + 1 AS n FROM support.case_runs WHERE ticket_id = %s",
                [ticket_id])
            run_no = (await cur.fetchone())["n"]
            thread_id = f"ticket:{ticket_id}:run:{run_no}"
            trace_id = tracing.new_trace_id() if tracing.tracer().enabled else None
            cur = await conn.execute(
                "INSERT INTO support.case_runs (ticket_id, run_no, thread_id, graph_version, trace_id) "
                "VALUES (%s, %s, %s, %s, %s) RETURNING id",
                [ticket_id, run_no, thread_id, GRAPH_VERSION, trace_id])
            return {"run_id": (await cur.fetchone())["id"], "thread_id": thread_id,
                    "trace_id": trace_id, "resumed": False}

    async def run(self, ticket_id: int) -> dict[str, Any]:
        run = await self._open_run(ticket_id)
        if "skipped" in run:
            log.info("ticket %s skipped: %s", ticket_id, run["skipped"])
            return run
        return await self._drive(ticket_id, run)

    async def resume(self, ticket_id: int) -> dict[str, Any]:
        """Wake the run waiting on an approval. A run already 'started' is one a crash
        interrupted mid-resume: it is continued the same way."""
        async with self.deps.pool.connection() as conn, conn.transaction():
            cur = await conn.execute(
                "SELECT id, thread_id, status, trace_id FROM support.case_runs WHERE ticket_id = %s "
                "AND status IN ('waiting', 'started') FOR UPDATE", [ticket_id])
            row = await cur.fetchone()
            if row is None:
                return {"skipped": "no paused run"}
            await conn.execute("UPDATE support.case_runs SET status = 'started' WHERE id = %s", [row["id"]])
        return await self._drive(ticket_id, {"run_id": row["id"], "thread_id": row["thread_id"],
                                             "trace_id": row["trace_id"], "resumed": True})

    async def _drive(self, ticket_id: int, run: dict[str, Any]) -> dict[str, Any]:
        """One invocation of the run, traced as one root span of the run's trace (a run that
        pauses and resumes shows two: "case_run" and "case_resume")."""
        t = tracing.tracer()
        if t.enabled and not run.get("trace_id"):
            # Tracing was turned on while the run was open.
            run["trace_id"] = tracing.new_trace_id()
            async with self.deps.pool.connection() as conn:
                await conn.execute("UPDATE support.case_runs SET trace_id = %s WHERE id = %s",
                                   [run["trace_id"], run["run_id"]])
        async with t.trace(trace_id=run.get("trace_id"),
                           name="case_resume" if run["resumed"] else "case_run",
                           session_id=tracing.ticket_session(ticket_id),
                           metadata={"ticket_id": ticket_id, "run_id": run["run_id"],
                                     "graph_version": GRAPH_VERSION},
                           tags=["copilot", GRAPH_VERSION]) as root:
            result = await self._invoke(ticket_id, run)
            if root is not None:
                root.end(output={k: result.get(k) for k in ("outcome", "route")})
        if t.enabled:
            await t.flush()
        return result

    async def _invoke(self, ticket_id: int, run: dict[str, Any]) -> dict[str, Any]:
        config = {"configurable": {"thread_id": run["thread_id"]}}
        graph_input: Any = CaseState(ticket_id=ticket_id, run_id=run["run_id"])
        snapshot = await self.graph.aget_state(config)
        if snapshot.values:
            if not snapshot.next:
                graph_input = None   # finished before the run row was closed
            elif any(t.interrupts for t in snapshot.tasks):
                # Paused for approval: the decisions are in the database; this only wakes it.
                graph_input = Command(resume={"ticket_id": ticket_id})
            else:
                graph_input = None   # continue from the last checkpoint
        try:
            if graph_input is None and not snapshot.next:
                values = snapshot.values
            else:
                values = await self.graph.ainvoke(graph_input, config)
        except Exception as exc:
            # The run stays open so the job's retry resumes it; the error is kept for the console.
            async with self.deps.pool.connection() as conn:
                await conn.execute("UPDATE support.case_runs SET error = %s WHERE id = %s",
                                   [f"{exc.__class__.__name__}: {exc}"[:2000], run["run_id"]])
            raise
        after = await self.graph.aget_state(config)
        if after.next:
            async with self.deps.pool.connection() as conn:
                await conn.execute("UPDATE support.case_runs SET status = 'waiting', error = NULL "
                                   "WHERE id = %s", [run["run_id"]])
            return {"run_id": run["run_id"], "thread_id": run["thread_id"],
                    "outcome": "awaiting_approval", "resumed": run["resumed"],
                    "route": after.values.get("route", [])}
        values = after.values or values
        outcome = values.get("outcome")
        async with self.deps.pool.connection() as conn:
            await conn.execute(
                "UPDATE support.case_runs SET status = 'completed', outcome = %s, error = NULL, "
                "finished_at = now() WHERE id = %s", [outcome, run["run_id"]])
        return {"run_id": run["run_id"], "thread_id": run["thread_id"], "outcome": outcome,
                "resumed": run["resumed"], "route": values.get("route", [])}

    async def fail(self, ticket_id: int, error: str) -> None:
        """Retries exhausted: close the run and hand the ticket to a person."""
        async with self.deps.pool.connection() as conn, conn.transaction():
            await conn.execute(
                "UPDATE support.case_runs SET status = 'failed', error = %s, finished_at = now() "
                "WHERE ticket_id = %s AND status IN ('started', 'waiting')", [error[:2000], ticket_id])
            await conn.execute(
                "UPDATE support.approvals SET status = 'expired', decided_by = 'worker', decided_at = now(), "
                "comment = 'withdrawn: the case run failed' WHERE ticket_id = %s AND status = 'pending'",
                [ticket_id])
            await conn.execute(
                "UPDATE support.tickets SET status = 'escalated', queue = 'triage', "
                "escalation_reason = %s, escalated_at = now(), updated_at = now() "
                "WHERE id = %s AND status IN ('processing', 'awaiting_approval')",
                [f"The copilot could not finish this ticket: {error[:300]}", ticket_id])
            await audit.record(conn, ticket_id=ticket_id, actor_type="system", actor_id="worker",
                               event_type="escalated", payload={
                                   "queue": "triage", "code": "run_failed", "reason": error[:500]})
