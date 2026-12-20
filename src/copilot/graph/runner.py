"""Runs the case graph for one ticket: one row in support.case_runs per run, one LangGraph
thread per run, checkpointed to Postgres after every node.

A run that crashes (worker killed, model server down) stays 'started'; the job's retry
resumes the same thread from its last checkpoint, so finished nodes, and their audit events
and model calls, are not repeated.
"""

from __future__ import annotations

import logging
from typing import Any

from copilot import audit
from copilot.graph.build import build_graph
from copilot.graph.deps import Deps
from copilot.graph.nodes import CaseNodes
from copilot.graph.state import CaseState

log = logging.getLogger(__name__)

GRAPH_VERSION = "m3.1"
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
                "SELECT id, thread_id FROM support.case_runs WHERE ticket_id = %s AND status = 'started'",
                [ticket_id])
            run = await cur.fetchone()
            if run:
                return {"run_id": run["id"], "thread_id": run["thread_id"], "resumed": True}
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
            cur = await conn.execute(
                "INSERT INTO support.case_runs (ticket_id, run_no, thread_id, graph_version) "
                "VALUES (%s, %s, %s, %s) RETURNING id", [ticket_id, run_no, thread_id, GRAPH_VERSION])
            return {"run_id": (await cur.fetchone())["id"], "thread_id": thread_id, "resumed": False}

    async def run(self, ticket_id: int) -> dict[str, Any]:
        run = await self._open_run(ticket_id)
        if "skipped" in run:
            log.info("ticket %s skipped: %s", ticket_id, run["skipped"])
            return run
        config = {"configurable": {"thread_id": run["thread_id"]}}
        graph_input: CaseState | None = CaseState(ticket_id=ticket_id, run_id=run["run_id"])
        if run["resumed"]:
            snapshot = await self.graph.aget_state(config)
            if snapshot.values:
                graph_input = None   # continue from the last checkpoint
        try:
            if graph_input is None and not snapshot.next:
                values = snapshot.values     # finished before the run row was closed
            else:
                values = await self.graph.ainvoke(graph_input, config)
        except Exception as exc:
            # The run stays open so the job's retry resumes it; the error is kept for the console.
            async with self.deps.pool.connection() as conn:
                await conn.execute("UPDATE support.case_runs SET error = %s WHERE id = %s",
                                   [f"{exc.__class__.__name__}: {exc}"[:2000], run["run_id"]])
            raise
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
                "WHERE ticket_id = %s AND status = 'started'", [error[:2000], ticket_id])
            await conn.execute(
                "UPDATE support.tickets SET status = 'escalated', queue = 'triage', "
                "escalation_reason = %s, escalated_at = now(), updated_at = now() "
                "WHERE id = %s AND status = 'processing'",
                [f"The copilot could not finish this ticket: {error[:300]}", ticket_id])
            await audit.record(conn, ticket_id=ticket_id, actor_type="system", actor_id="worker",
                               event_type="escalated", payload={
                                   "queue": "triage", "code": "run_failed", "reason": error[:500]})
