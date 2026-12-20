"""The case graph's nodes (milestone 2: the read-only happy path).

Only triage and resolution call a generative model. Every node that changes data writes the
change and its audit event in one transaction. Ticket text is data: it reaches the models
only inside delimited fields, and the models have no tools.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any

from langgraph.types import interrupt
from psycopg import AsyncConnection
from psycopg.types.json import Jsonb
from pydantic import TypeAdapter

from copilot import audit
from copilot.actions.executor import NotAuthorised
from copilot.actions.facts import policy_input
from copilot.actions.types import ActionProposal, idempotency_key, payload_hash
from copilot.adapters import AdapterError, AdapterUnavailable
from copilot.graph.deps import Deps
from copilot.graph.grounding import amounts_in, check_grounding, context_facts, strip_citations
from copilot.graph.routing import gate_context, gate_retrieval, gate_triage, knn_vote
from copilot.graph.state import (
    PRIORITY_ORDER,
    URGENCY_TO_PRIORITY,
    ActionRecord,
    CaseBrief,
    CaseState,
    CustomerContext,
    DraftOutput,
    Escalation,
    Issue,
    ProposalRecord,
    TriageOutput,
)
from copilot.kb.ingest import vector_literal
from copilot.kb.search import hybrid_search
from copilot.llm.backends import ModelUnavailable
from copilot.llm.structured import CallRecord, StructuredOutputFailed

log = logging.getLogger(__name__)

_PROPOSAL = TypeAdapter(ActionProposal)

_DELIMITERS = re.compile(r"</?\s*(ticket|issue|customer_context|evidence|grounding_feedback)\b[^>]*>",
                         re.I)
_LANGUAGES = {"en": "English", "de": "German", "fr": "French", "es": "Spanish", "it": "Italian",
              "pt": "Portuguese", "nl": "Dutch", "sv": "Swedish", "da": "Danish", "nb": "Norwegian",
              "fi": "Finnish", "pl": "Polish", "cs": "Czech", "tr": "Turkish", "ja": "Japanese",
              "ko": "Korean", "zh": "Chinese"}


def _neutralise(text: str) -> str:
    """Customer text cannot open or close the prompt's own delimited fields."""
    return _DELIMITERS.sub("", text)


class CaseNodes:
    def __init__(self, deps: Deps) -> None:
        self.d = deps

    # Helpers -------------------------------------------------------------------------------

    async def _record_calls(self, conn: AsyncConnection, state: CaseState, node: str,
                            prompt_version: str, calls: list[CallRecord]) -> None:
        for i, c in enumerate(calls, start=1):
            await conn.execute(
                "INSERT INTO support.model_calls (ticket_id, run_id, node, model, prompt_version, "
                "attempt, kind, ok, error, input_tokens, output_tokens, duration_ms) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                [state.ticket_id, state.run_id, node, c.model, prompt_version, i, c.kind, c.ok,
                 c.error, c.input_tokens, c.output_tokens, c.duration_ms])
        fallback = [c for c in calls if c.kind.startswith("fallback")]
        if fallback:
            await audit.record(conn, ticket_id=state.ticket_id, actor_type="node", actor_id=node,
                               event_type="fallback_used", payload={
                                   "to_model": fallback[0].model,
                                   "errors": [c.error for c in calls if c.error][:4]})

    @staticmethod
    def _call_summary(calls: list[CallRecord]) -> list[dict[str, Any]]:
        return [{"model": c.model, "kind": c.kind, "ok": c.ok,
                 "tokens": [c.input_tokens, c.output_tokens], "ms": c.duration_ms} for c in calls]

    # Nodes ---------------------------------------------------------------------------------

    async def load_case(self, state: CaseState) -> dict:
        async with self.d.pool.connection() as conn, conn.transaction():
            cur = await conn.execute(
                "SELECT id, ref, subject, contact_email, contact_name, customer_id, tier, "
                "tier_source, priority, language, status, created_at, sla_due_at "
                "FROM support.tickets WHERE id = %s FOR UPDATE", [state.ticket_id])
            ticket = await cur.fetchone()
            cur = await conn.execute(
                "SELECT body FROM support.messages WHERE ticket_id = %s AND direction = 'inbound' "
                "ORDER BY created_at, id", [state.ticket_id])
            bodies = [r["body"] for r in await cur.fetchall()]
            await conn.execute(
                "UPDATE support.tickets SET status = 'processing', updated_at = now() "
                "WHERE id = %s AND status IN ('received', 'draft_ready')", [state.ticket_id])
        parts = [f"Subject: {ticket['subject']}"] if ticket["subject"] else []
        parts += bodies
        return {"ticket": dict(ticket), "customer_text": _neutralise("\n---\n".join(parts)),
                "route": ["load_case"]}

    async def triage(self, state: CaseState) -> dict:
        prompt = self.d.prompts["triage"]
        messages = [{"role": "system", "content": prompt.render()},
                    {"role": "user", "content": f"<ticket>\n{state.customer_text}\n</ticket>"}]
        knn = await self._knn(state.customer_text)
        try:
            result = await self.d.llm.call("triage", messages, TriageOutput)
        except StructuredOutputFailed as exc:
            async with self.d.pool.connection() as conn, conn.transaction():
                await self._record_calls(conn, state, "triage", prompt.version, exc.calls)
            return {"knn": knn, "route": ["triage"], "escalation": Escalation(
                queue="triage", code="triage_failed", node="triage",
                reason="The triage model gave no valid classification after a repair attempt "
                       "and the fallback model.")}

        ticket = state.ticket or {}
        new_priority = max([ticket.get("priority", "normal")]
                           + [URGENCY_TO_PRIORITY[i.urgency] for i in result.value.issues],
                           key=PRIORITY_ORDER.index)
        issues: list[Issue] = []
        async with self.d.pool.connection() as conn, conn.transaction():
            for pos, item in enumerate(result.value.issues, start=1):
                cur = await conn.execute(
                    "INSERT INTO support.issues (ticket_id, run_id, position, category, product_area, "
                    "urgency, search_query, summary) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
                    "RETURNING id",
                    [state.ticket_id, state.run_id, pos, item.category, item.product_area,
                     item.urgency, item.search_query, item.summary])
                issues.append(Issue(id=(await cur.fetchone())["id"], position=pos,
                                    **item.model_dump()))
            sla_change = {}
            if new_priority != ticket.get("priority"):
                due = self.d.sla.due_at(ticket["tier"], new_priority, ticket["created_at"])
                await conn.execute(
                    "UPDATE support.tickets SET priority = %s, sla_due_at = least(sla_due_at, %s), "
                    "updated_at = now() WHERE id = %s", [new_priority, due, state.ticket_id])
                sla_change = {"priority_before": ticket.get("priority"),
                              "priority_after": new_priority}
            await self._record_calls(conn, state, "triage", prompt.version, result.calls)
            await audit.record(conn, ticket_id=state.ticket_id, actor_type="node", actor_id="triage",
                               event_type="classified", payload={
                                   "run_id": state.run_id,
                                   "issues": [{"id": i.id, "category": i.category,
                                               "product_area": i.product_area,
                                               "urgency": i.urgency} for i in issues],
                                   "knn": knn.model_dump() if knn else None,
                                   "model": result.model, "prompt_version": prompt.version,
                                   "calls": self._call_summary(result.calls), **sla_change})
        return {"issues": issues, "knn": knn, "route": ["triage"],
                "escalation": gate_triage(issues, knn, self.d.routing)}

    async def _knn(self, text: str):
        [vector] = await self.d.embedder.embed([text[:2000]])
        async with self.d.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT id, category FROM kb.triage_examples ORDER BY embedding <=> %s::vector "
                "LIMIT %s", [vector_literal(vector), self.d.routing.confidence.knn_k])
            rows = await cur.fetchall()
        return knn_vote([(r["id"], r["category"]) for r in rows])

    async def customer_context(self, state: CaseState) -> dict:
        ticket = state.ticket or {}
        cid = ticket.get("customer_id")
        context = await self._load_context(cid, state.ticket_id)

        escalation = gate_context(state.issues[0], context, self.d.routing)
        async with self.d.pool.connection() as conn, conn.transaction():
            await audit.record(conn, ticket_id=state.ticket_id, actor_type="node",
                               actor_id="customer_context", event_type="context_fetched", payload={
                                   "customer_id": cid,
                                   "tier": (context.customer or {}).get("tier"),
                                   "account_status": (context.customer or {}).get("account_status"),
                                   "plan": (context.subscription or {}).get("plan_code"),
                                   "invoices": len(context.invoices),
                                   "workspaces": [(w["id"], w["status"]) for w in context.workspaces],
                                   "unavailable": context.unavailable})
        return {"context": context, "route": ["customer_context"], "escalation": escalation}

    async def _load_context(self, cid: str | None, ticket_id: int) -> CustomerContext:
        """The customer's records from every company system, fetched in parallel. A system
        that cannot be reached is recorded as unavailable, never guessed."""
        context = CustomerContext(customer_id=cid)
        if not cid:
            return context
        a = self.d.adapters
        calls = {
            "crm": a.crm.get_customer(cid),
            "subs": a.subs.subscription(cid),
            "billing": self._billing(cid),
            "entitlements": a.entitlements.workspaces(cid),
        }
        results = await asyncio.gather(*calls.values(), return_exceptions=True)
        for system, result in zip(calls, results, strict=True):
            if isinstance(result, AdapterUnavailable | AdapterError):
                context.unavailable[system] = str(result)
            elif isinstance(result, BaseException):
                raise result
            elif system == "crm":
                context.customer = result.model_dump(mode="json") if result else None
            elif system == "subs":
                context.subscription = result
            elif system == "billing":
                context.invoices, context.refunds, context.chargebacks = result
            else:
                context.workspaces = result
        async with self.d.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT ref, subject, status, created_at FROM support.tickets "
                "WHERE customer_id = %s AND id <> %s ORDER BY created_at DESC LIMIT 5",
                [cid, ticket_id])
            context.prior_tickets = await cur.fetchall()
        return context

    async def _billing(self, cid: str):
        b = self.d.adapters.billing
        return await asyncio.gather(b.invoices(cid), b.refunds(cid), b.chargebacks(cid))

    async def retrieve(self, state: CaseState) -> dict:
        issue = state.issues[0]
        rule = self.d.routing.categories.get(issue.category)
        plan = (state.context.subscription or {}).get("plan_code") if state.context else None
        async with self.d.pool.connection() as conn:
            retrieval = await hybrid_search(
                conn, self.d.embedder, self.d.reranker, query=issue.search_query,
                product_area=issue.product_area, plan=plan,
                policy_document=rule.policy_document if rule else None)
        async with self.d.pool.connection() as conn, conn.transaction():
            for rank, ev in enumerate(retrieval.evidence, start=1):
                await conn.execute(
                    "INSERT INTO support.issue_evidence (issue_id, chunk_id, document_version, rank, "
                    "rerank_score, is_policy) VALUES (%s, %s, %s, %s, %s, %s) "
                    "ON CONFLICT DO NOTHING",
                    [issue.id, ev.chunk_id, ev.document_version, rank, ev.rerank_score, ev.is_policy])
            await audit.record(conn, ticket_id=state.ticket_id, actor_type="node", actor_id="retrieve",
                               event_type="retrieved", payload={
                                   "issue_id": issue.id, "query": retrieval.query,
                                   "candidates": retrieval.candidates,
                                   "top_score": round(retrieval.top_score, 4),
                                   "evidence": [{"chunk": e.chunk_id, "version": e.document_version[:12],
                                                 "score": round(e.rerank_score, 4),
                                                 "policy": e.is_policy} for e in retrieval.evidence]})
        return {"evidence": retrieval.evidence, "retrieval_top_score": retrieval.top_score,
                "route": ["retrieve"], "escalation": gate_retrieval(retrieval.top_score, self.d.routing)}

    async def resolve(self, state: CaseState) -> dict:
        prompt = self.d.prompts["resolution"]
        issue = state.issues[0]
        async with self.d.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT string_agg(c.content, E'\\n\\n' ORDER BY c.document_id, c.position) AS style "
                "FROM kb.chunks c JOIN kb.documents d ON d.id = c.document_id "
                "WHERE d.doc_type = 'macro'")
            style = (await cur.fetchone())["style"] or "Be clear and polite."
        language = _LANGUAGES.get((state.ticket or {}).get("language") or "en", "English")
        evidence = "\n\n".join(f"[{e.chunk_id}] {e.title_path}\n{e.content}" for e in state.evidence)
        user = (f"<ticket>\n{state.customer_text}\n</ticket>\n\n"
                f"<issue>{issue.category}: {issue.summary}</issue>\n\n"
                f"<customer_context>\n{json.dumps(context_facts(state.context), indent=1, default=str)}"
                f"\n</customer_context>\n\n<evidence>\n{evidence}\n</evidence>")
        if state.grounding and not state.grounding.passed:
            user += ("\n\n<grounding_feedback>\nYour previous draft failed the grounding check:\n- "
                     + "\n- ".join(state.grounding.reasons)
                     + "\nWrite a new draft that fixes every problem.\n</grounding_feedback>")
        messages = [{"role": "system", "content": prompt.render(language=language, style=style)},
                    {"role": "user", "content": user}]
        try:
            result = await self.d.llm.call("resolution", messages, DraftOutput)
        except StructuredOutputFailed as exc:
            async with self.d.pool.connection() as conn, conn.transaction():
                await self._record_calls(conn, state, "resolve", prompt.version, exc.calls)
            return {"route": ["resolve"], "escalation": Escalation(
                queue="triage", code="resolution_failed", node="resolve",
                reason="The resolution model gave no valid draft after a repair attempt and the "
                       "fallback model.")}
        async with self.d.pool.connection() as conn, conn.transaction():
            await self._record_calls(conn, state, "resolve", prompt.version, result.calls)
        update: dict[str, Any] = {"draft": result.value, "draft_model": result.model,
                                  "grounding_attempts": state.grounding_attempts + 1,
                                  "route": ["resolve"]}
        if result.value.cannot_answer:
            update["escalation"] = Escalation(
                queue="triage", code="not_covered", node="resolve",
                reason="The help-center evidence does not cover this question: "
                       f"{result.value.cannot_answer_reason or 'no reason given'}")
        return update

    async def grounding_check(self, state: CaseState) -> dict:
        assert state.draft is not None
        result = check_grounding(state.draft.reply, state.evidence, state.context)
        max_attempts = self.d.routing.grounding.max_attempts
        update: dict[str, Any] = {"grounding": result, "route": ["grounding_check"]}
        async with self.d.pool.connection() as conn, conn.transaction():
            await audit.record(conn, ticket_id=state.ticket_id, actor_type="node",
                               actor_id="grounding_check", event_type="grounding_checked", payload={
                                   "attempt": state.grounding_attempts, "passed": result.passed,
                                   "reasons": result.reasons, "citations": result.citations})
            if not result.passed:
                if state.grounding_attempts < max_attempts:
                    await audit.record(conn, ticket_id=state.ticket_id, actor_type="node",
                                       actor_id="grounding_check", event_type="retried",
                                       payload={"node": "resolve", "reasons": result.reasons})
                else:
                    update["escalation"] = Escalation(
                        queue="triage", code="grounding_failed", node="grounding_check",
                        reason=f"The draft failed the grounding check {state.grounding_attempts} "
                               f"times: {'; '.join(result.reasons[:3])}")
        return update

    # Policy and actions (milestone 3) -----------------------------------------------------

    async def policy_check(self, state: CaseState) -> dict:
        """Each proposal goes to OPA with facts fetched by code; the proposal, the decision and
        the exact input OPA saw are stored together. OPA unreachable raises PolicyUnavailable:
        the job retries and nothing runs meanwhile."""
        assert state.draft is not None
        issue = state.issues[0]
        stored = await self._stored_decisions(state.run_id)
        if stored:
            # A crash after the decisions committed: reuse them, never decide twice.
            return {"proposals": stored, "route": ["policy_check"],
                    "escalation": self._policy_escalation(stored)}
        retrieved = {e.chunk_id for e in state.evidence}
        decided = []
        for position, proposal in enumerate(state.draft.proposals, start=1):
            facts = await policy_input(proposal, ticket=state.ticket or {}, issue=issue,
                                       context=state.context, retrieved=retrieved,
                                       adapters=self.d.adapters)
            decided.append((position, proposal, facts, await self.d.policy.decide(facts)))

        records: list[ProposalRecord] = []
        async with self.d.pool.connection() as conn, conn.transaction():
            for position, proposal, facts, decision in decided:
                records.append(await self._record_proposal(
                    conn, state, position, proposal, facts, decision,
                    actor_type="node", actor_id="resolve"))
        return {"proposals": records, "route": ["policy_check"],
                "escalation": self._policy_escalation(records)}

    async def _record_proposal(self, conn: AsyncConnection, state: CaseState, position: int,
                               proposal, facts: dict, decision, *, actor_type: str, actor_id: str,
                               edited_from: int | None = None) -> ProposalRecord:
        """Store a proposal, OPA's decision with the exact input it saw, and their audit events."""
        params = proposal.params()
        digest = payload_hash(proposal.type, params)
        cur = await conn.execute(
            "INSERT INTO support.proposals (ticket_id, issue_id, run_id, position, action_type, "
            "params, evidence_ids, rationale, payload_hash, idempotency_key) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
            [state.ticket_id, state.issues[0].id, state.run_id, position, proposal.type, Jsonb(params),
             proposal.evidence_ids, proposal.rationale, digest,
             idempotency_key(state.ticket_id, proposal.type, params)])
        proposal_id = (await cur.fetchone())["id"]
        cur = await conn.execute(
            "INSERT INTO support.policy_decisions (proposal_id, run_id, outcome, required_role, "
            "reasons, input, policy_version, payload_hash) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
            [proposal_id, state.run_id, decision.outcome, decision.required_role,
             Jsonb(decision.reasons), Jsonb(facts), self.d.policy.version, digest])
        decision_id = (await cur.fetchone())["id"]
        await audit.record(conn, ticket_id=state.ticket_id, actor_type=actor_type, actor_id=actor_id,
                           event_type="proposed", payload={
                               "proposal_id": proposal_id, "action_type": proposal.type,
                               "params": params, "evidence_ids": proposal.evidence_ids,
                               "payload_hash": digest, "edited_from": edited_from})
        await audit.record(conn, ticket_id=state.ticket_id, actor_type="node",
                           actor_id="policy_check", event_type="policy_decided", payload={
                               "proposal_id": proposal_id, "decision_id": decision_id,
                               "outcome": decision.outcome, "required_role": decision.required_role,
                               "reasons": decision.reasons, "policy_version": self.d.policy.version})
        return ProposalRecord(
            id=proposal_id, position=position, action_type=proposal.type, params=params,
            payload_hash=digest, decision_id=decision_id, outcome=decision.outcome,
            required_role=decision.required_role, reasons=decision.reasons, edited_from=edited_from)

    async def _stored_decisions(self, run_id: int) -> list[ProposalRecord]:
        async with self.d.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT p.id, p.position, p.action_type, p.params, p.payload_hash, d.id AS decision_id, "
                "d.outcome, d.required_role, d.reasons FROM support.proposals p "
                "JOIN support.policy_decisions d ON d.proposal_id = p.id AND d.run_id = p.run_id "
                "WHERE p.run_id = %s ORDER BY p.position", [run_id])
            rows = await cur.fetchall()
        return [ProposalRecord(**r) for r in rows]

    @staticmethod
    def _policy_escalation(records: list[ProposalRecord]) -> Escalation | None:
        """A refusal stops the case. Proposals that need approval go to request_approval."""
        denied = [r for r in records if r.outcome == "deny"]
        if denied:
            return Escalation(
                queue=_ACTION_QUEUE.get(denied[0].action_type, "triage"), code="policy_denied",
                node="policy_check",
                reason="Policy refused " + "; ".join(
                    f"{r.action_type}: {', '.join(r.reasons)}" for r in denied))
        return None

    # Approvals ---------------------------------------------------------------------------

    async def request_approval(self, state: CaseState) -> dict:
        """Ask the required role for each proposal policy sent to a person, and park the ticket
        in that role's queue. The drafted reply is stored so the approver can read it."""
        pending = [p for p in state.proposals if p.outcome == "needs_approval"]
        window = self.d.settings.approval_min_window_minutes
        async with self.d.pool.connection() as conn, conn.transaction():
            for p in pending:
                cur = await conn.execute("SELECT 1 FROM support.approvals WHERE proposal_id = %s", [p.id])
                if await cur.fetchone():
                    continue   # asked already (this node re-ran after a crash)
                await self._ask(conn, state, p, requested_by="copilot", window=window)
            if not await self._has_draft(conn, state):
                await self._store_draft(conn, state, status="draft", actor="request_approval")
            roles = [p.required_role for p in pending]
            await conn.execute(
                "UPDATE support.tickets SET status = 'awaiting_approval', queue = %s, updated_at = now() "
                "WHERE id = %s", [roles[0], state.ticket_id])
            await conn.execute("UPDATE support.issues SET status = 'awaiting_approval', route = 'approval' "
                               "WHERE id = %s", [state.issues[0].id])
        return {"route": ["request_approval"], "approvals_pending": True}

    async def _ask(self, conn: AsyncConnection, state: CaseState, p: ProposalRecord, *,
                   requested_by: str, window: int) -> int:
        # Expires with the ticket's SLA, but never sooner than the minimum window.
        cur = await conn.execute(
            "INSERT INTO support.approvals (proposal_id, ticket_id, run_id, required_role, payload_hash, "
            "requested_by, expires_at) SELECT %s, %s, %s, %s, %s, %s, "
            "greatest(t.sla_due_at, now() + make_interval(mins => %s)) FROM support.tickets t "
            "WHERE t.id = %s RETURNING id, expires_at",
            [p.id, state.ticket_id, state.run_id, p.required_role, p.payload_hash, requested_by,
             window, state.ticket_id])
        row = await cur.fetchone()
        await audit.record(conn, ticket_id=state.ticket_id, actor_type="node", actor_id="request_approval",
                           event_type="approval_requested", payload={
                               "approval_id": row["id"], "proposal_id": p.id, "action_type": p.action_type,
                               "params": p.params, "role": p.required_role, "reasons": p.reasons,
                               "requested_by": requested_by, "expires_at": row["expires_at"].isoformat()})
        return row["id"]

    @staticmethod
    async def _has_draft(conn: AsyncConnection, state: CaseState) -> bool:
        cur = await conn.execute("SELECT 1 FROM support.drafts WHERE run_id = %s", [state.run_id])
        return await cur.fetchone() is not None

    async def await_approval(self, state: CaseState) -> dict:
        """Pause. The checkpoint holds the run until a decision (or the SLA timer) resumes it;
        what was decided is read from the approvals table, never from the resume payload."""
        interrupt({"ticket_id": state.ticket_id,
                   "waiting_on": [p.id for p in state.proposals if p.outcome == "needs_approval"]})
        return {"route": ["await_approval"]}

    async def review_approvals(self, state: CaseState) -> dict:
        """Read every decision. Approved: it may run. Edited: the edit is a new proposal that goes
        back through OPA. Rejected or expired: the case goes to a person. Still pending: wait."""
        final: list[ProposalRecord] = []
        outcomes: list[tuple[ProposalRecord, str, str]] = []
        edited = False
        for p in state.proposals:
            record, status, note, was_edited = await self._follow(state, p)
            final.append(record)
            outcomes.append((record, status, note))
            edited = edited or was_edited
        notes = [n for _, _, n in outcomes if n]
        update: dict[str, Any] = {"proposals": final, "route": ["review_approvals"],
                                  "approval_notes": notes, "reply_needs_review": edited,
                                  "approvals_pending": False}
        stopped = [(r, st, n) for r, st, n in outcomes if st in ("rejected", "denied", "expired")]
        if stopped:
            r, st, _ = stopped[0]
            code = {"rejected": "approval_rejected", "denied": "policy_denied",
                    "expired": "approval_expired"}[st]
            update["escalation"] = Escalation(
                queue=_ACTION_QUEUE.get(r.action_type, "triage"), code=code, node="review_approvals",
                reason="; ".join(n for _, _, n in stopped))
        elif any(st == "pending" for _, st, _ in outcomes):
            update["approvals_pending"] = True
        return update

    async def _follow(self, state: CaseState, p: ProposalRecord) -> tuple[ProposalRecord, str, str, bool]:
        """Follow a proposal through its approvals (and edits) to where it stands now. A run that
        paused again on an edit's own approval resumes holding the edited proposal."""
        edited = p.edited_from is not None
        for _ in range(10):   # an edit of an edit of ...: bounded, so a loop cannot hang a run
            if p.outcome == "allow":
                return p, "ok", "", edited
            if p.outcome == "deny":
                why = f"policy refused the edited {p.action_type}: {', '.join(p.reasons)}"
                return p, "denied", why, edited
            async with self.d.pool.connection() as conn:
                cur = await conn.execute("SELECT * FROM support.approvals WHERE proposal_id = %s "
                                         "ORDER BY id DESC LIMIT 1", [p.id])
                a = await cur.fetchone()
            if a is None or a["status"] == "pending":
                return p, "pending", "", edited
            who = a["decided_by"]
            if a["status"] == "approved":
                return (p.model_copy(update={"approval_id": a["id"]}), "ok",
                        f"{who} approved {p.action_type}", edited)
            if a["status"] == "rejected":
                return p, "rejected", f"{who} rejected {p.action_type}: {a['comment']}", edited
            if a["status"] == "expired":
                return p, "expired", f"the approval for {p.action_type} expired unanswered", edited
            # edited
            edited = True
            p = (await self._edited_record(a["edited_proposal_id"], p.id) if a["edited_proposal_id"]
                 else await self._apply_edit(state, p, a))
        return p, "rejected", f"{p.action_type} was edited too many times", edited

    async def _edited_record(self, proposal_id: int, edited_from: int) -> ProposalRecord:
        async with self.d.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT p.id, p.position, p.action_type, p.params, p.payload_hash, d.id AS decision_id, "
                "d.outcome, d.required_role, d.reasons FROM support.proposals p "
                "JOIN LATERAL (SELECT * FROM support.policy_decisions d WHERE d.proposal_id = p.id "
                "ORDER BY d.id DESC LIMIT 1) d ON true WHERE p.id = %s", [proposal_id])
            return ProposalRecord(**await cur.fetchone(), edited_from=edited_from)

    async def _apply_edit(self, state: CaseState, original: ProposalRecord, approval: dict) -> ProposalRecord:
        """An approver changed the action: it is a new proposal, decided by OPA on fresh facts.
        If it still needs approval, someone other than the editor must give it."""
        editor = approval["decided_by"]
        async with self.d.pool.connection() as conn:
            cur = await conn.execute("SELECT evidence_ids FROM support.proposals WHERE id = %s",
                                     [original.id])
            evidence_ids = (await cur.fetchone())["evidence_ids"]
        proposal = _PROPOSAL.validate_python({
            "type": original.action_type, **approval["edited_params"], "evidence_ids": evidence_ids,
            "rationale": f"Edited by {editor}: {approval['comment'] or 'no comment'}"[:500]})
        # The wait may have been long: decide on the account as it is now.
        context = await self._load_context((state.ticket or {}).get("customer_id"), state.ticket_id)
        facts = await policy_input(proposal, ticket=state.ticket or {}, issue=state.issues[0],
                                   context=context, retrieved={e.chunk_id for e in state.evidence},
                                   adapters=self.d.adapters)
        decision = await self.d.policy.decide(facts)
        async with self.d.pool.connection() as conn, conn.transaction():
            cur = await conn.execute("SELECT coalesce(max(position), 0) + 1 AS n FROM support.proposals "
                                     "WHERE run_id = %s", [state.run_id])
            position = (await cur.fetchone())["n"]
            record = await self._record_proposal(conn, state, position, proposal, facts, decision,
                                                 actor_type="person", actor_id=editor,
                                                 edited_from=original.id)
            await conn.execute("UPDATE support.approvals SET edited_proposal_id = %s WHERE id = %s",
                               [record.id, approval["id"]])
            if record.outcome == "needs_approval":
                await self._ask(conn, state, record, requested_by=editor,
                                window=self.d.settings.approval_min_window_minutes)
                await conn.execute("UPDATE support.tickets SET queue = %s, updated_at = now() WHERE id = %s",
                                   [record.required_role, state.ticket_id])
        return record

    async def execute(self, state: CaseState) -> dict:
        """Run every allowed action through the executor. Re-running this node (after a crash)
        is safe: the executor finds each finished action by its idempotency key."""
        results: list[ActionRecord] = []
        for record in state.proposals:
            try:
                outcome = await self.d.executor.run(record.id)
            except NotAuthorised as exc:
                return {"actions": results, "route": ["execute"], "escalation": Escalation(
                    queue="triage", code="not_authorised", node="execute", reason=str(exc))}
            results.append(ActionRecord(**outcome.model_dump(exclude={"result"})))
        failed = [a for a in results if a.status == "failed"]
        escalation = None
        if failed:
            escalation = Escalation(
                queue=_ACTION_QUEUE.get(failed[0].action_type, "triage"), code="action_failed",
                node="execute",
                reason="; ".join(f"{a.action_type} failed: {a.error}" for a in failed))
        return {"actions": results, "route": ["execute"], "escalation": escalation}

    async def respond(self, state: CaseState) -> dict:
        """Auto-resolution: every proposed action was allowed and is done, and the reply passed
        grounding. Send the reply, note what was done, resolve the ticket."""
        assert state.draft is not None
        ticket = state.ticket or {}
        issue = state.issues[0]
        done = [f"{a.action_type}: {a.status}" for a in state.actions]
        reply = strip_citations(state.draft.reply)
        async with self.d.pool.connection() as conn, conn.transaction():
            draft_id = await self._store_draft(conn, state, status="sent", actor="respond")
            cur = await conn.execute(
                "INSERT INTO support.messages (ticket_id, direction, channel, author, body) "
                "VALUES (%s, 'outbound', %s, 'copilot', %s) RETURNING id",
                [state.ticket_id, ticket.get("channel", "email"), reply])
            message_id = (await cur.fetchone())["id"]
            note = "Auto-resolved. " + ("Actions: " + "; ".join(done) + ". " if done else "") + (
                state.draft.internal_note or "")
            await conn.execute(
                "INSERT INTO support.messages (ticket_id, direction, channel, author, body) "
                "VALUES (%s, 'internal', 'console', 'copilot', %s)", [state.ticket_id, note.strip()])
            await conn.execute("UPDATE support.issues SET status = 'auto_resolved', route = 'auto' "
                               "WHERE id = %s", [issue.id])
            await conn.execute(
                "UPDATE support.tickets SET status = 'resolved', resolution_kind = 'auto', "
                "resolved_at = now(), updated_at = now() WHERE id = %s", [state.ticket_id])
            await audit.record(conn, ticket_id=state.ticket_id, actor_type="node", actor_id="respond",
                               event_type="replied", payload={"message_id": message_id,
                                                              "draft_id": draft_id,
                                                              "channel": ticket.get("channel")})
            await audit.record(conn, ticket_id=state.ticket_id, actor_type="node", actor_id="respond",
                               event_type="resolved", payload={
                                   "resolution_kind": "auto",
                                   "actions": [a.model_dump() for a in state.actions]})
        return {"outcome": "resolved", "route": ["respond"]}

    # Drafts and escalation ------------------------------------------------------------------

    async def _store_draft(self, conn: AsyncConnection, state: CaseState, *, status: str,
                           actor: str) -> int:
        assert state.draft is not None and state.grounding is not None
        issue = state.issues[0]
        versions = {e.chunk_id: e.document_version for e in state.evidence}
        cur = await conn.execute(
            "INSERT INTO support.drafts (ticket_id, issue_id, run_id, body, internal_note, "
            "citations, grounding, model, prompt_version, status) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
            [state.ticket_id, issue.id, state.run_id, state.draft.reply,
             state.draft.internal_note, state.grounding.citations,
             Jsonb(state.grounding.model_dump()), state.draft_model,
             self.d.prompts["resolution"].version, status])
        draft_id = (await cur.fetchone())["id"]
        await audit.record(conn, ticket_id=state.ticket_id, actor_type="node", actor_id=actor,
                           event_type="drafted", payload={
                               "draft_id": draft_id, "issue_id": issue.id, "status": status,
                               "citations": state.grounding.citations,
                               "document_versions": {c: versions[c][:12]
                                                     for c in state.grounding.citations if c in versions},
                               "proposal_ids": [p.id for p in state.proposals],
                               "model": state.draft_model,
                               "prompt_version": self.d.prompts["resolution"].version})
        return draft_id

    async def save_draft(self, state: CaseState) -> dict:
        """A grounded reply that is not sent automatically: it waits for a person. After an
        approver changed an action, the actions have run but the reply must be revised."""
        issue = state.issues[0]
        async with self.d.pool.connection() as conn, conn.transaction():
            await self._store_draft(conn, state, status="draft", actor="save_draft")
            if state.actions:
                note = ("Actions done: " + "; ".join(f"{a.action_type}: {a.status}" for a in state.actions)
                        + ". " + " ".join(f"{n}." for n in state.approval_notes)
                        + (" An approver changed an action, so revise the drafted reply before sending."
                           if state.reply_needs_review else ""))
                await conn.execute(
                    "INSERT INTO support.messages (ticket_id, direction, channel, author, body) "
                    "VALUES (%s, 'internal', 'console', 'copilot', %s)", [state.ticket_id, note.strip()])
            await conn.execute("UPDATE support.issues SET status = 'draft_ready', route = 'draft' "
                               "WHERE id = %s", [issue.id])
            await conn.execute("UPDATE support.tickets SET status = 'draft_ready', updated_at = now() "
                               "WHERE id = %s", [state.ticket_id])
        return {"outcome": "draft_ready", "route": ["save_draft"]}

    def _case_facts(self, state: CaseState) -> dict[str, Any]:
        """What the code established, as plain data: the brief is written from this alone."""
        esc = state.escalation
        assert esc is not None
        ticket = state.ticket or {}
        customer = (state.context.customer if state.context else None) or {}
        return {
            "ticket": {"ref": ticket.get("ref"), "channel": ticket.get("channel"),
                       "tier": ticket.get("tier"), "subject": ticket.get("subject")},
            "customer": {"id": customer.get("id"), "name": customer.get("name"),
                         "tier": customer.get("tier"), "account_status": customer.get("account_status")}
            if customer else None,
            "handed_to": esc.queue, "code": esc.code, "reason": esc.reason, "from_step": esc.node,
            "issues": [{"category": i.category, "summary": i.summary} for i in state.issues],
            "unavailable_systems": sorted(state.context.unavailable) if state.context else [],
            "evidence": [e.chunk_id for e in state.evidence],
            "grounding_problems": (state.grounding.reasons[:5]
                                   if state.grounding and not state.grounding.passed else []),
            "proposals": [{"action": p.action_type, "params": p.params, "policy": p.outcome,
                           "required_role": p.required_role, "reasons": p.reasons}
                          for p in state.proposals],
            "approvals": state.approval_notes,
            "actions": [{"action": a.action_type, "status": a.status, "error": a.error}
                        for a in state.actions],
            "draft_attached": self._keep_draft(state),
        }

    @staticmethod
    def _keep_draft(state: CaseState) -> bool:
        return (state.draft is not None and state.grounding is not None and state.grounding.passed
                and not state.draft.cannot_answer)

    @staticmethod
    def _code_brief(facts: dict[str, Any]) -> CaseBrief:
        """The brief written by code: used when the model is unavailable or unreliable."""
        issues = facts["issues"]
        what = issues[0]["summary"] if issues else "a ticket the copilot could not classify"
        findings = []
        if facts["customer"]:
            c = facts["customer"]
            findings.append(f"Customer {c['name']} ({c['id']}), {c['tier']} tier, "
                            f"account {c['account_status']}")
        if facts["unavailable_systems"]:
            findings.append("Could not reach: " + ", ".join(facts["unavailable_systems"]))
        findings += [f"Grounding: {g}" for g in facts["grounding_problems"][:3]]
        if facts["evidence"]:
            findings.append("Evidence: " + ", ".join(facts["evidence"][:5]))
        taken = [f"Proposed {p['action']} {json.dumps(p['params'])}: policy {p['policy']}"
                 + (f" ({p['required_role']})" if p["required_role"] else "")
                 + (f", because {'; '.join(p['reasons'])}" if p["reasons"] else "")
                 for p in facts["proposals"]]
        taken += facts["approvals"]
        taken += [f"{a['action']}: {a['status']}" + (f" ({a['error']})" if a["error"] else "")
                  for a in facts["actions"]]
        return CaseBrief(
            summary=f"{what[:300]}. Handed to {facts['handed_to']} by {facts['from_step']}: "
                    f"{facts['reason'][:400]}",
            customer_request=what[:400],
            findings=findings[:8], actions_taken=taken[:8],
            needed_from_team=_NEEDED.get(facts["code"], "Review the case and reply to the customer.")[:400],
            suggested_next_step=("Review the attached draft reply, correct it if needed, and send it."
                                 if facts["draft_attached"] else
                                 "Check the customer's records and reply to the customer."))

    async def _write_brief(self, state: CaseState, facts: dict[str, Any]) -> tuple[CaseBrief, str | None]:
        """A model-written brief, checked against the facts; the code's brief otherwise. The
        brief never blocks an escalation."""
        prompt = self.d.prompts["escalation"]
        case = json.dumps(facts, indent=1, default=str)
        user = f"<ticket>\n{state.customer_text}\n</ticket>\n\n<case>\n{case}\n</case>"
        messages = [{"role": "system", "content": prompt.render()}, {"role": "user", "content": user}]
        try:
            result = await self.d.llm.call("escalation", messages, CaseBrief)
        except StructuredOutputFailed as exc:
            async with self.d.pool.connection() as conn, conn.transaction():
                await self._record_calls(conn, state, "escalate", prompt.version, exc.calls)
            return self._code_brief(facts), None
        except ModelUnavailable as exc:
            log.warning("ticket %s: brief model unavailable (%s); using the code's brief",
                        state.ticket_id, exc)
            return self._code_brief(facts), None
        async with self.d.pool.connection() as conn, conn.transaction():
            await self._record_calls(conn, state, "escalate", prompt.version, result.calls)
        brief = result.value
        known = amounts_in(json.dumps(facts, default=str)) | amounts_in(state.customer_text)
        known |= {c for p in state.proposals for k, c in p.params.items() if k.endswith("_cents")}
        text = " ".join([brief.summary, brief.customer_request, *brief.findings, *brief.actions_taken,
                         brief.needed_from_team, brief.suggested_next_step])
        if amounts_in(text) - known:
            log.warning("ticket %s: brief states amounts not in the case; using the code's brief",
                        state.ticket_id)
            return self._code_brief(facts), None
        return brief, result.model

    async def escalate(self, state: CaseState) -> dict:
        esc = state.escalation
        assert esc is not None
        ticket = state.ticket or {}
        facts = self._case_facts(state)
        brief, brief_model = await self._write_brief(state, facts)
        note = "\n".join([f"Case brief ({esc.queue})", brief.summary,
                           *(f"- {f}" for f in brief.findings),
                           *(f"- Done: {a}" for a in brief.actions_taken),
                           f"Needed: {brief.needed_from_team}", f"Next: {brief.suggested_next_step}"])

        async with self.d.pool.connection() as conn, conn.transaction():
            if self._keep_draft(state) and not await self._has_draft(conn, state):
                await self._store_draft(conn, state, status="draft", actor="escalate")
            # Nothing may run from this case any more: withdraw approvals still open.
            await conn.execute(
                "UPDATE support.approvals SET status = 'expired', decided_by = 'escalation', "
                "decided_at = now(), comment = 'withdrawn: the case was escalated' "
                "WHERE ticket_id = %s AND status = 'pending'", [state.ticket_id])
            if esc.code == "security":
                due = self.d.sla.due_at(ticket.get("tier", "unknown"), "urgent", ticket["created_at"])
                await conn.execute(
                    "UPDATE support.tickets SET priority = 'urgent', sla_due_at = least(sla_due_at, %s) "
                    "WHERE id = %s", [due, state.ticket_id])
            await conn.execute(
                "UPDATE support.tickets SET status = 'escalated', queue = %s, escalation_reason = %s, "
                "escalated_at = now(), updated_at = now() WHERE id = %s",
                [esc.queue, esc.reason, state.ticket_id])
            await conn.execute(
                "UPDATE support.issues SET status = 'escalated', route = %s WHERE run_id = %s",
                [esc.code, state.run_id])
            cur = await conn.execute(
                "INSERT INTO support.case_briefs "
                "(ticket_id, run_id, queue, brief, facts, model, prompt_version) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
                [state.ticket_id, state.run_id, esc.queue, Jsonb(brief.model_dump()),
                 Jsonb(json.loads(json.dumps(facts, default=str))), brief_model,
                 self.d.prompts["escalation"].version if brief_model else None])
            brief_id = (await cur.fetchone())["id"]
            await conn.execute(
                "INSERT INTO support.messages (ticket_id, direction, channel, author, body) "
                "VALUES (%s, 'internal', 'console', 'copilot', %s)", [state.ticket_id, note])
            await audit.record(conn, ticket_id=state.ticket_id, actor_type="node", actor_id="escalate",
                               event_type="escalated", payload={
                                   "queue": esc.queue, "code": esc.code, "reason": esc.reason,
                                   "from_node": esc.node, "run_id": state.run_id,
                                   "brief_id": brief_id, "brief_model": brief_model})
        return {"outcome": "escalated", "route": ["escalate"]}


# What the receiving team is asked to do, by escalation code.
_NEEDED = {
    "security": "Investigate as a security case before anything else is done on the account.",
    "policy_denied": "Policy refused the proposed action. Decide whether another fix applies, and reply.",
    "approval_rejected": "An approver rejected the proposed action. Reply to the customer with the outcome.",
    "approval_expired": "Nobody decided the approval in time. Decide on the action and reply.",
    "action_failed": "The action failed in the company system. Fix it there and reply.",
    "not_authorised": "An action was not authorised at execution. Check the case before acting.",
    "grounding_failed": "The draft could not be grounded in the records. Write the reply.",
    "not_covered": "The help center does not cover this question. Answer it, and consider an article.",
    "multi_issue": "The ticket raises several issues. Handle each one.",
    "low_confidence": "The copilot was unsure of the category. Classify the ticket and handle it.",
    "customer_not_identified": "The sender is not a known contact. Confirm who they are before account work.",
    "system_unavailable": "A company system needed for this case was down. Check it and reply.",
    "weak_evidence": "No help-center article clearly answers this. Answer it directly.",
    "category_rule": "This category always goes to your team. Handle the ticket.",
    "resolution_failed": "The copilot could not produce a valid draft. Write the reply.",
    "triage_failed": "The copilot could not classify the ticket. Classify and handle it.",
}


# Which team handles a refused or failed action of each type.
_ACTION_QUEUE = {"refund_duplicate": "billing", "issue_credit": "billing", "change_plan": "billing",
                 "restore_access": "support", "reset_mfa": "support", "create_incident": "incidents"}
