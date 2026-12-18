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
    def __init__(self, script: dict[str, list[Response]] | None = None) -> None:
        self.script: dict[str, list[Response]] = defaultdict(list, script or {})
        self.calls: list[tuple[str, list[dict]]] = []

    def add(self, model: str, *responses: Response) -> None:
        self.script[model].extend(responses)

    def models_called(self) -> list[str]:
        return [m for m, _ in self.calls]

    async def complete(self, *, model, messages, schema, temperature, think, max_tokens) -> Completion:
        self.calls.append((model, messages))
        if not self.script[model]:
            raise AssertionError(f"unscripted call to {model}")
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
