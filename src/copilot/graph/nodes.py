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

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

from copilot import audit
from copilot.actions.executor import NotAuthorised
from copilot.actions.facts import policy_input
from copilot.actions.types import idempotency_key, payload_hash
from copilot.adapters import AdapterError, AdapterUnavailable
from copilot.graph.deps import Deps
from copilot.graph.grounding import check_grounding, context_facts, strip_citations
from copilot.graph.routing import gate_context, gate_retrieval, gate_triage, knn_vote
from copilot.graph.state import (
    PRIORITY_ORDER,
    URGENCY_TO_PRIORITY,
    ActionRecord,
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
from copilot.llm.structured import CallRecord, StructuredOutputFailed

log = logging.getLogger(__name__)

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
        context = CustomerContext(customer_id=cid)
        if cid:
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
                    [cid, state.ticket_id])
                context.prior_tickets = await cur.fetchall()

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
                params = proposal.params()
                digest = payload_hash(proposal.type, params)
                cur = await conn.execute(
                    "INSERT INTO support.proposals (ticket_id, issue_id, run_id, position, action_type, "
                    "params, evidence_ids, rationale, payload_hash, idempotency_key) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
                    [state.ticket_id, issue.id, state.run_id, position, proposal.type, Jsonb(params),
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
                await audit.record(conn, ticket_id=state.ticket_id, actor_type="node", actor_id="resolve",
                                   event_type="proposed", payload={
                                       "proposal_id": proposal_id, "action_type": proposal.type,
                                       "params": params, "evidence_ids": proposal.evidence_ids,
                                       "payload_hash": digest})
                await audit.record(conn, ticket_id=state.ticket_id, actor_type="node",
                                   actor_id="policy_check", event_type="policy_decided", payload={
                                       "proposal_id": proposal_id, "decision_id": decision_id,
                                       "outcome": decision.outcome, "required_role": decision.required_role,
                                       "reasons": decision.reasons, "policy_version": self.d.policy.version})
                records.append(ProposalRecord(
                    id=proposal_id, position=position, action_type=proposal.type, params=params,
                    payload_hash=digest, decision_id=decision_id, outcome=decision.outcome,
                    required_role=decision.required_role, reasons=decision.reasons))
        return {"proposals": records, "route": ["policy_check"],
                "escalation": self._policy_escalation(records)}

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
        denied = [r for r in records if r.outcome == "deny"]
        if denied:
            return Escalation(
                queue=_ACTION_QUEUE.get(denied[0].action_type, "triage"), code="policy_denied",
                node="policy_check",
                reason="Policy refused " + "; ".join(
                    f"{r.action_type}: {', '.join(r.reasons)}" for r in denied))
        pending = [r for r in records if r.outcome == "needs_approval"]
        if pending:
            role = pending[0].required_role or "support_lead"
            return Escalation(
                queue=role, code="needs_approval", node="policy_check",
                reason="Needs approval by " + "; ".join(
                    f"{r.required_role} for {r.action_type} ({', '.join(r.reasons)})" for r in pending))
        return None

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
        """A grounded reply that is not sent automatically: it waits for a person."""
        issue = state.issues[0]
        async with self.d.pool.connection() as conn, conn.transaction():
            await self._store_draft(conn, state, status="draft", actor="save_draft")
            await conn.execute("UPDATE support.issues SET status = 'draft_ready', route = 'draft' "
                               "WHERE id = %s", [issue.id])
            await conn.execute("UPDATE support.tickets SET status = 'draft_ready', updated_at = now() "
                               "WHERE id = %s", [state.ticket_id])
        return {"outcome": "draft_ready", "route": ["save_draft"]}

    async def escalate(self, state: CaseState) -> dict:
        esc = state.escalation
        assert esc is not None
        ticket = state.ticket or {}
        found = [f"Escalated by {esc.node}: {esc.reason}"]
        if state.issues:
            found.append("Issues: " + "; ".join(f"{i.category} ({i.summary})" for i in state.issues))
        if state.context and state.context.unavailable:
            found.append("Unavailable systems: " + ", ".join(sorted(state.context.unavailable)))
        if state.evidence:
            found.append("Evidence: " + ", ".join(e.chunk_id for e in state.evidence))
        if state.grounding and not state.grounding.passed:
            found.append("Grounding problems: " + "; ".join(state.grounding.reasons[:5]))
        for p in state.proposals:
            found.append(f"Proposal {p.action_type} {json.dumps(p.params)}: {p.outcome}"
                         + (f" ({p.required_role})" if p.required_role else "")
                         + f" because {'; '.join(p.reasons)}")
        for a in state.actions:
            found.append(f"Action {a.action_type}: {a.status}" + (f" ({a.error})" if a.error else ""))
        keep_draft = (state.draft is not None and state.grounding is not None and state.grounding.passed
                      and not state.draft.cannot_answer)
        if keep_draft:
            found.append("A grounded draft reply is attached for review.")

        async with self.d.pool.connection() as conn, conn.transaction():
            if keep_draft:
                await self._store_draft(conn, state, status="draft", actor="escalate")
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
            await conn.execute(
                "INSERT INTO support.messages (ticket_id, direction, channel, author, body) "
                "VALUES (%s, 'internal', 'console', 'copilot', %s)",
                [state.ticket_id, "\n".join(found)])
            await audit.record(conn, ticket_id=state.ticket_id, actor_type="node", actor_id="escalate",
                               event_type="escalated", payload={
                                   "queue": esc.queue, "code": esc.code, "reason": esc.reason,
                                   "from_node": esc.node, "run_id": state.run_id})
        return {"outcome": "escalated", "route": ["escalate"]}


# Which team handles a refused or failed action of each type.
_ACTION_QUEUE = {"refund_duplicate": "billing", "issue_credit": "billing", "change_plan": "billing",
                 "restore_access": "support", "reset_mfa": "support", "create_incident": "incidents"}
