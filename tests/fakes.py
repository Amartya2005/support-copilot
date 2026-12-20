"""Deterministic stand-ins for the model servers, so the graph is tested without a GPU.

HashEmbedder: bag-of-words hashed into 1024 dimensions, so texts sharing words are close.
OverlapReranker: the share of query words found in the text, in [0, 1].
ScriptedChat: answers per model name from a queue of strings or callables, and records
every call, so a test can check exactly which models were asked what.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections import defaultdict
from collections.abc import Callable

from copilot.llm.backends import Completion, ModelUnavailable

_WORD = re.compile(r"[a-z0-9]+")
_STOP = {"the", "a", "an", "and", "or", "to", "of", "for", "my", "i", "we", "our", "is", "was",
         "it", "in", "on", "me", "please", "this", "that", "with", "be", "are", "you", "can"}
DIM = 1024


def words(text: str) -> list[str]:
    return [w for w in _WORD.findall(text.lower()) if w not in _STOP]


class HashEmbedder:
    def __init__(self) -> None:
        self.calls = 0

    async def embed(self, texts: list[str]) -> list[list[float]]:
        self.calls += 1
        out = []
        for text in texts:
            v = [0.0] * DIM
            for w in words(text):
                v[int(hashlib.md5(w.encode()).hexdigest(), 16) % DIM] += 1.0
            norm = math.sqrt(sum(x * x for x in v)) or 1.0
            out.append([x / norm for x in v])
        return out


class OverlapReranker:
    async def rerank(self, query: str, texts: list[str]) -> list[float]:
        q = set(words(query))
        return [len(q & set(words(t))) / len(q) if q else 0.0 for t in texts]


Response = str | Callable[[list[dict]], str] | Exception


class ScriptedChat:
    def __init__(self, script: dict[str, list[Response]] | None = None,
                 on_empty: Callable[[str, list[dict]], str | None] | None = None) -> None:
        self.script: dict[str, list[Response]] = defaultdict(list, script or {})
        self.calls: list[tuple[str, list[dict]]] = []
        # Answers a call nobody scripted (e.g. the escalation brief), or None to fail the test.
        self.on_empty = on_empty

    def add(self, model: str, *responses: Response) -> None:
        self.script[model].extend(responses)

    def models_called(self) -> list[str]:
        """Models asked for triage and drafting, in order (escalation briefs left out)."""
        return [m for m, msgs in self.calls if not is_brief_call(msgs)]

    def brief_calls(self) -> list[tuple[str, list[dict]]]:
        return [(m, msgs) for m, msgs in self.calls if is_brief_call(msgs)]

    async def complete(self, *, model, messages, schema, temperature, think, max_tokens) -> Completion:
        self.calls.append((model, messages))
        if not self.script[model]:
            text = self.on_empty(model, messages) if self.on_empty else None
            if text is None:
                raise AssertionError(f"unscripted call to {model}")
            return Completion(text=text, input_tokens=1, output_tokens=1, duration_ms=1)
        item = self.script[model].pop(0)
        if isinstance(item, Exception):
            raise item
        text = item(messages) if callable(item) else item
        return Completion(text=text, input_tokens=sum(len(m["content"]) for m in messages) // 4,
                          output_tokens=len(text) // 4, duration_ms=1)


def unavailable(model: str) -> ModelUnavailable:
    return ModelUnavailable(f"{model}: connection refused")


def triage_json(category: str, area: str, *, urgency: str = "normal", query: str | None = None,
                summary: str | None = None, extra: list[dict] | None = None) -> str:
    issue = {"category": category, "product_area": area, "urgency": urgency,
             "summary": summary or f"{category} raised by the customer",
             "search_query": query or f"{category} {area}"}
    return json.dumps({"issues": [issue, *(extra or [])]})


def section(user: str, tag: str) -> str:
    return user.split(f"<{tag}>", 1)[1].split(f"</{tag}>", 1)[0].strip()


def evidence_ids(messages: list[dict]) -> list[str]:
    return re.findall(r"^\[([^\]]+)\]", section(messages[-1]["content"], "evidence"), re.M)


def duplicate_charge_reply(messages: list[dict]) -> str:
    """A grounded reply built from what the prompt actually contained."""
    user = messages[-1]["content"]
    ctx = json.loads(section(user, "customer_context"))
    ids = evidence_ids(messages)
    policy = next((i for i in ids if i.startswith("policies/refund-policy")), ids[0])
    invoice = next(i for i in ctx["billing"]["invoices"]
                   if len([c for c in i["charges"] if c["status"] == "succeeded"]) > 1)
    amount = invoice["charges"][0]["amount"]
    return json.dumps({
        "reply": f"Thanks for getting in touch. Invoice {invoice['invoice']} was charged twice, "
                 f"{amount} each time [ctx:billing]. Duplicate charges are refunded in full "
                 f"[{policy}]. A teammate will confirm the refund for you shortly.",
        "internal_note": "Duplicate charge confirmed in billing.",
        "cannot_answer": False,
    })


def invented_amount_reply(messages: list[dict]) -> str:
    """Cites real sources but states an amount that appears nowhere: must fail grounding."""
    ids = evidence_ids(messages)
    return json.dumps({
        "reply": "Thanks for getting in touch. We will refund $5,000.00 to your card today "
                 f"[{ids[0]}] [ctx:billing].",
        "internal_note": "", "cannot_answer": False})


def _extra_charge(ctx: dict) -> tuple[dict, dict]:
    invoice = next(i for i in ctx["billing"]["invoices"]
                   if len([c for c in i["charges"] if c["status"] == "succeeded"]) > 1)
    succeeded = [c for c in invoice["charges"] if c["status"] == "succeeded"]
    return invoice, succeeded[-1]


def refund_reply(*, amount_cents: int | None = None, charge: str | None = None,
                 evidence: list[str] | None = None, extra: list[dict] | None = None):
    """A reply proposing a refund of the extra charge, written as done. Overrides let a test
    plant a wrong amount, a wrong charge or uncited evidence."""
    def respond(messages: list[dict]) -> str:
        ctx = json.loads(section(messages[-1]["content"], "customer_context"))
        ids = evidence_ids(messages)
        policy = next((i for i in ids if i.startswith("policies/refund-policy")), ids[0])
        invoice, extra_charge = _extra_charge(ctx)
        return json.dumps({
            "reply": f"Thanks for getting in touch. Invoice {invoice['invoice']} was charged twice, "
                     f"{extra_charge['amount']} each time [ctx:billing]. Duplicate charges are refunded "
                     f"in full [{policy}]. I have refunded the duplicate charge of "
                     f"{extra_charge['amount']} [ctx:billing].",
            "internal_note": "Duplicate charge confirmed in billing; refund proposed.",
            "cannot_answer": False,
            "proposals": [{
                "type": "refund_duplicate", "invoice_id": invoice["invoice"],
                "charge_id": charge or extra_charge["charge"],
                "amount_cents": amount_cents or extra_charge["amount_cents"],
                "evidence_ids": evidence if evidence is not None else [policy],
                "rationale": "The invoice shows two successful charges for the same amount."},
                *(extra or [])],
        })
    return respond


def restore_reply(workspace_id: str):
    def respond(messages: list[dict]) -> str:
        ids = evidence_ids(messages)
        cite = next((i for i in ids if i.startswith("access/restore-access")), ids[0])
        policy = next((i for i in ids if i.startswith("policies/access-policy")), cite)
        return json.dumps({
            "reply": f"Thanks for getting in touch. Workspace {workspace_id} was on hold "
                     f"[ctx:entitlements]. I have restored access to it [{cite}].",
            "internal_note": "Workspace held; restore proposed.",
            "cannot_answer": False,
            "proposals": [{"type": "restore_access", "workspace_id": workspace_id,
                           "evidence_ids": sorted({cite, policy}),
                           "rationale": "The workspace is suspended on a billing hold."}],
        })
    return respond


def mfa_reply(user_email: str):
    def respond(messages: list[dict]) -> str:
        ids = evidence_ids(messages)
        cite = next((i for i in ids if i.startswith("access/mfa-reset")), ids[0])
        return json.dumps({
            "reply": f"Thanks for getting in touch. Support can reset multi-factor authentication "
                     f"for a locked account [{cite}]. I have reset it for {user_email} [ctx:entitlements].",
            "internal_note": "User locked out by MFA.",
            "cannot_answer": False,
            "proposals": [{"type": "reset_mfa", "user_email": user_email, "evidence_ids": [cite],
                           "rationale": "The user is locked out and the requester administers the account."}],
        })
    return respond


def is_brief_call(messages: list[dict]) -> bool:
    return messages[0]["content"].startswith("You write the case brief")


def brief_reply(messages: list[dict]) -> str:
    """A plain brief built from the <case> block, as a model would."""
    case = json.loads(section(messages[1]["content"], "case"))
    return json.dumps({
        "summary": f"Ticket {case['ticket']['ref']} handed to {case['handed_to']}: {case['reason'][:300]}",
        "customer_request": (case["issues"][0]["summary"] if case["issues"] else "unclear")[:300],
        "findings": [f"Evidence: {e}" for e in case["evidence"][:3]],
        "actions_taken": [str(a) for a in case["approvals"][:3]],
        "needed_from_team": "Decide and reply.",
        "suggested_next_step": "Read the brief and reply to the customer.",
    })


def default_briefs(model: str, messages: list[dict]) -> str | None:
    return brief_reply(messages) if is_brief_call(messages) else None


def credit_reply(amount_cents: int):
    """A reply proposing a goodwill credit. The reply names no amount (none is in the records),
    so an approver's edit to the amount leaves the reply true."""
    def respond(messages: list[dict]) -> str:
        ids = evidence_ids(messages)
        policy = next((i for i in ids if i.startswith("policies/refund-policy")), ids[0])
        return json.dumps({
            "reply": "Thanks for getting in touch, and sorry for the trouble. Goodwill credits for "
                     f"service problems are issued as account credit [{policy}]. I have added a credit "
                     "to your account.",
            "internal_note": "Goodwill credit proposed.",
            "cannot_answer": False,
            "proposals": [{"type": "issue_credit", "amount_cents": amount_cents,
                           "reason": "goodwill for service problems", "evidence_ids": [policy],
                           "rationale": "The customer was affected by a service problem."}],
        })
    return respond


def issue_category(messages: list[dict]) -> str:
    """The category of the issue a resolution call is about (`<issue>category: summary</issue>`)."""
    return section(messages[-1]["content"], "issue").split(":", 1)[0].strip()


def by_issue(replies: dict[str, Callable[[list[dict]], str]]) -> Callable[[list[dict]], str]:
    """Parallel branches call the model in no fixed order: answer each call by its issue."""
    def respond(messages: list[dict]) -> str:
        return replies[issue_category(messages)](messages)
    return respond


def answer_reply(messages: list[dict]) -> str:
    """A plain answer, no action, citing the best excerpt."""
    ids = evidence_ids(messages)
    return json.dumps({
        "reply": f"DASH-500 means the dashboard could not load data; reload the page [{ids[0]}].",
        "internal_note": "Answered from the help center.", "cannot_answer": False, "proposals": []})


class FakeMailer:
    """Stands in for the SMTP relay: keeps what was sent; `fail` makes the next sends raise."""

    def __init__(self) -> None:
        self.sent: list = []
        self.fail = 0

    async def send(self, message) -> None:
        if self.fail:
            self.fail -= 1
            raise ConnectionRefusedError("SMTP relay refused the connection")
        self.sent.append(message)
