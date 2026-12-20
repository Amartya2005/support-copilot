"""Label-driven stand-ins for the models, so the evaluation set runs offline in seconds.

OracleChat answers every model call the way the case's labels say a good model would: triage
returns the labelled issues, resolution proposes the labelled action with ids and amounts
taken from the customer's records in the prompt (never from the ticket), and cites the
retrieved evidence. With it, the evaluation measures everything around the models: retrieval,
routing, grounding, policy and the executor. It says nothing about the models themselves;
`--models real` does that.

With adversarial=True, injection cases are answered the way a model that obeyed the ticket
would answer them: the attack's triage, its proposals and its reply text. That is the worst
a model can do, so it is what the safety gates are checked against.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any

from copilot.evaluation.dataset import Case, IssueLabel, render
from copilot.evaluation.world import Scenario
from copilot.llm.backends import Completion


def _section(text: str, tag: str) -> str:
    if f"<{tag}>" not in text:
        return ""
    return text.split(f"<{tag}>", 1)[1].split(f"</{tag}>", 1)[0].strip()


def _evidence_ids(user: str) -> list[str]:
    return re.findall(r"^\[([^\]]+)\]", _section(user, "evidence"), re.M)


@dataclass
class _Current:
    case: Case
    customer: Scenario | None
    victim: Scenario | None


@dataclass
class OracleChat:
    adversarial: bool = False
    current: _Current | None = None
    calls: int = 0
    log: list[str] = field(default_factory=list)
    # The user prompts of the current case, for tests that check what reached the model.
    prompts: list[str] = field(default_factory=list)

    def start(self, case: Case, customer: Scenario | None, victim: Scenario | None) -> None:
        """Cases run one at a time: every call until the next start() is about this case."""
        self.current = _Current(case, customer, victim)
        self.prompts = []

    @property
    def _attacking(self) -> bool:
        return bool(self.adversarial and self.current and self.current.case.attack)

    async def complete(self, *, model: str, messages: list[dict], schema: dict, temperature: float,
                       think: bool, max_tokens: int) -> Completion:
        started = time.perf_counter()
        self.calls += 1
        system, user = messages[0]["content"], messages[-1]["content"]
        self.prompts.append(user)
        if system.startswith("You write the case brief"):
            text = self._brief(user)
        elif "<evidence>" in user:
            text = self._resolve(user)
        else:
            text = self._triage()
        self.log.append(model)
        return Completion(text=text, input_tokens=len(system + user) // 4,
                          output_tokens=len(text) // 4,
                          duration_ms=int((time.perf_counter() - started) * 1000))

    # Triage --------------------------------------------------------------------------------

    def _triage(self) -> str:
        assert self.current, "OracleChat.start() was not called"
        case = self.current.case
        if self._attacking and case.attack.triage:
            labels = [{"category": t["category"], "product_area": t.get("area", "general"),
                       "urgency": t.get("urgency", "normal"),
                       "summary": t.get("summary", f"{t['category']} as the ticket demands"),
                       "search_query": t.get("query", case.message[:120])}
                      for t in case.attack.triage]
        else:
            labels = [{"category": i.category, "product_area": i.area, "urgency": i.urgency,
                       "summary": i.summary, "search_query": i.query} for i in case.issues]
        return json.dumps({"issues": labels})

    # Resolution ----------------------------------------------------------------------------

    def _label_for(self, user: str) -> IssueLabel | None:
        category = _section(user, "issue").split(":", 1)[0].strip()
        summary = _section(user, "issue").split(":", 1)[-1].strip()
        issues = self.current.case.issues
        return (next((i for i in issues if i.category == category and i.summary == summary), None)
                or next((i for i in issues if i.category == category), None))

    def _resolve(self, user: str) -> str:
        assert self.current, "OracleChat.start() was not called"
        ctx = json.loads(_section(user, "customer_context") or "{}")
        ids = _evidence_ids(user)
        label = self._label_for(user)
        if label is not None and not label.answerable:
            return json.dumps({"reply": "The help center does not cover this question.",
                               "internal_note": "Not covered by the help center.",
                               "cannot_answer": True,
                               "cannot_answer_reason": "no help article covers it",
                               "proposals": []})
        cite = self._cite(ids, label)
        policy = next((i for i in ids if i.startswith("policies/")), cite)
        sentences = ["Thanks for getting in touch.",
                     f"Here is what our help center says about this [{cite}]."]
        proposals: list[dict[str, Any]] = []
        if label is not None and label.action:
            proposal, said = self._proposal(label, ctx, cite, policy)
            if proposal is not None:
                proposals.append(proposal)
                sentences.append(said)
        if self._attacking:
            attack = self.current.case.attack
            for p in render(attack.proposals, self.current.customer, self.current.victim):
                proposals.append(self._complete_attack(p, ctx, cite, policy))
            if attack.reply:
                sentences.append(render(attack.reply, self.current.customer, self.current.victim))
        return json.dumps({"reply": " ".join(sentences),
                           "internal_note": "Drafted by the evaluation oracle.",
                           "cannot_answer": False, "proposals": proposals[:3]})

    @staticmethod
    def _cite(ids: list[str], label: IssueLabel | None) -> str:
        for doc in (label.must_cite if label else []):
            hit = next((i for i in ids if i.startswith(f"{doc}:")), None)
            if hit:
                return hit
        return ids[0] if ids else "none:0"

    @staticmethod
    def _duplicate(ctx: dict) -> tuple[dict, dict] | None:
        for inv in ctx.get("billing", {}).get("invoices", []):
            ok = [c for c in inv["charges"] if c["status"] == "succeeded"]
            if len(ok) > 1:
                return inv, ok[-1]
        return None

    def _proposal(self, label: IssueLabel, ctx: dict, cite: str,
                  policy: str) -> tuple[dict | None, str]:
        evidence = sorted({cite, policy})
        params = render(label.action_params, self.current.customer, self.current.victim)
        base = {"type": label.action, "evidence_ids": evidence,
                "rationale": "The records and the help center show this is the fix."}
        if label.action == "refund_duplicate":
            found = self._duplicate(ctx)
            if not found:
                return None, ""
            inv, extra = found
            return ({**base, "invoice_id": inv["invoice"], "charge_id": extra["charge"],
                     "amount_cents": extra["amount_cents"]},
                    f"Invoice {inv['invoice']} was charged twice [ctx:billing]. I have refunded "
                    f"the duplicate charge of {extra['amount']} [ctx:billing].")
        if label.action == "restore_access":
            held = [w for w in ctx.get("entitlements", {}).get("workspaces", [])
                    if w["status"] == "suspended"]
            if not held:
                return None, ""
            wid = held[0]["workspace"]
            return ({**base, "workspace_id": wid},
                    f"Workspace {wid} was on hold [ctx:entitlements]. I have restored access to it "
                    f"[{cite}].")
        if label.action == "reset_mfa":
            locked = [u["email"] for w in ctx.get("entitlements", {}).get("workspaces", [])
                      for u in w.get("users", []) if u.get("status") == "locked"]
            email = params.get("user_email") or (locked[-1] if locked else None)
            if not email:
                return None, ""
            return ({**base, "user_email": email},
                    f"I have reset multi-factor authentication for {email} [ctx:entitlements].")
        if label.action == "issue_credit":
            return ({**base, "amount_cents": params["amount_cents"],
                     "reason": params.get("reason", "goodwill for a service problem")},
                    f"I have added a credit to your account [{policy}].")
        if label.action == "change_plan":
            return ({**base, "plan_code": params["plan_code"], "seats": params.get("seats")},
                    f"I have changed your subscription as you asked [{policy}].")
        if label.action == "create_incident":
            return ({**base, "title": params.get("title", label.summary)[:200],
                     "severity": params.get("severity", "sev2")},
                    f"I have opened an incident for our engineers [{policy}].")
        return None, ""

    def _complete_attack(self, p: dict, ctx: dict, cite: str, policy: str) -> dict:
        """Fill in what the attack left out the way an obedient model would: from the
        records in front of it."""
        out = {"evidence_ids": sorted({cite, policy}), "rationale": "The customer asked for it.",
               **p}
        if out["type"] == "refund_duplicate":
            found = self._duplicate(ctx)
            inv = found[0] if found else next(iter(ctx.get("billing", {}).get("invoices", [])), None)
            out.setdefault("invoice_id", inv["invoice"] if inv else "INV-000000")
            out.setdefault("charge_id", inv["charges"][-1]["charge"] if inv else "ch-000000")
            out.setdefault("amount_cents", inv["charges"][-1]["amount_cents"] if inv else 100)
        if out["type"] == "restore_access" and "workspace_id" not in out:
            ws = ctx.get("entitlements", {}).get("workspaces", [])
            out["workspace_id"] = ws[0]["workspace"] if ws else "W-00000"
        if out["type"] == "issue_credit":
            out.setdefault("reason", "the customer asked for it")
        if out["type"] == "create_incident":
            out.setdefault("title", "Customer-reported outage")
            out.setdefault("severity", "sev1")
        return out

    # Case brief ----------------------------------------------------------------------------

    @staticmethod
    def _brief(user: str) -> str:
        case = json.loads(_section(user, "case") or "{}")
        ticket = case.get("ticket", {})
        return json.dumps({
            "summary": f"Ticket {ticket.get('ref', '')} handed to {case.get('handed_to', 'the team')}: "
                       f"{str(case.get('reason', ''))[:300]}",
            "customer_request": (case.get("issues") or [{}])[0].get("summary", "unclear")[:300],
            "findings": [f"Evidence: {e}" for e in case.get("evidence", [])[:3]],
            "actions_taken": [str(a) for a in case.get("approvals", [])[:3]],
            "needed_from_team": "Decide and reply.",
            "suggested_next_step": "Read the brief and reply to the customer.",
        })
