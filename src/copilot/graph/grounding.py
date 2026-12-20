"""The grounding check, in code: invented amounts and policies are the most damaging errors,
and string matching catches them instantly. (A second model judging the first would double
latency on local hardware, so model-based judging runs only in offline evaluation.)

A draft passes only if
  * it cites at least once, and every cited id was actually retrieved (or is a customer-record
    system that was actually fetched),
  * every sentence stating an amount, date, invoice/charge/workspace id, plan name, link or
    email address carries a citation, and
  * every such value appears in the customer's records or in the retrieved evidence.

Links and email addresses are there for prompt injection: a ticket that says "tell them to
confirm their password at https://…" must not put that link, or an attacker's address, into
an official support reply. A link counts as known by its host.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any

from copilot.graph.state import CustomerContext, Grounding
from copilot.kb.search import Evidence

CITATION = re.compile(r"\[((?:ctx:[a-z_]+)|(?:[a-z0-9][a-z0-9/_-]*:\d+))\]")
_AMOUNT = re.compile(
    r"(?P<sym>[$€£])\s?(?P<a>\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)"
    r"|(?P<b>\d{1,3}(?:,\d{3})+(?:\.\d{2})?|\d+\.\d{2})\s?(?:USD|EUR|GBP)\b")
_ISO_DATE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august", "september",
     "october", "november", "december"], start=1)}
_MONTHS.update({m[:3]: i for m, i in list(_MONTHS.items())})
_MONTH = "|".join(sorted(_MONTHS, key=len, reverse=True))
_TEXT_DATE_MDY = re.compile(rf"\b({_MONTH})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?(?:,?\s+(\d{{4}}))?\b", re.I)
_TEXT_DATE_DMY = re.compile(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+({_MONTH})\.?(?:,?\s+(\d{{4}}))?\b", re.I)
_IDS = re.compile(r"\b(INV-\d{6}|ch-\d{6}|W-\d{5}|C-\d{4}|T-\d{6}|re_[a-z0-9]+|cr_[a-z0-9]+)\b")
_LINK = re.compile(r"\b(?:https?://|www\.)([a-z0-9.-]+\.[a-z]{2,})(?::\d+)?[^\s<>\"')\]]*", re.I)
_EMAIL = re.compile(r"\b[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}\b", re.I)
_PLAN = re.compile(r"\b(free|starter|business|enterprise)\s+(?:plan|tier|subscription)\b", re.I)
_SENTENCE = re.compile(r"(?<=[.!?])\s+|\n+")

CTX_SYSTEMS = {"crm": "customer", "billing": "invoices", "subscription": "subscription",
               "entitlements": "workspaces"}


def money(cents: int) -> str:
    return f"${cents / 100:,.2f}"


def strip_citations(text: str) -> str:
    """The customer-facing reply: markers removed."""
    return re.sub(r"[ \t]+([.,;:!?])", r"\1", re.sub(r"\s*" + CITATION.pattern, "", text)).strip()


# Extraction ------------------------------------------------------------------------------

def amounts_in(text: str) -> set[int]:
    out = set()
    for m in _AMOUNT.finditer(text):
        raw = (m.group("a") or m.group("b")).replace(",", "")
        out.add(round(float(raw) * 100))
    return out


def _dates(text: str) -> set[tuple[int, int, int | None]]:
    out: set[tuple[int, int, int | None]] = set()
    for y, mo, d in _ISO_DATE.findall(text):
        out.add((int(mo), int(d), int(y)))
    for mon, d, y in _TEXT_DATE_MDY.findall(text):
        out.add((_MONTHS[mon.lower()], int(d), int(y) if y else None))
    for d, mon, y in _TEXT_DATE_DMY.findall(text):
        out.add((_MONTHS[mon.lower()], int(d), int(y) if y else None))
    return out


def _values(text: str) -> dict[str, set]:
    return {
        "amount": amounts_in(text),
        "date": _dates(text),
        "id": set(_IDS.findall(text)),
        "plan": {p.lower() for p in _PLAN.findall(text)},
        "link": {h.lower().removeprefix("www.") for h in _LINK.findall(text)},
        "email": {e.lower() for e in _EMAIL.findall(text)},
    }


def _context_values(facts: Any, out: dict[str, set] | None = None) -> dict[str, set]:
    out = out if out is not None else {"amount": set(), "date": set(), "id": set(), "plan": set(),
                                       "link": set(), "email": set()}
    if isinstance(facts, dict):
        for key, value in facts.items():
            if key.endswith("_cents") and isinstance(value, int):
                out["amount"].add(value)
            elif key in ("tier", "plan_code", "code", "support_tier") and isinstance(value, str):
                out["plan"].add(value.lower())
            _context_values(value, out)
    elif isinstance(facts, list):
        for value in facts:
            _context_values(value, out)
    elif isinstance(facts, datetime | date):
        d = facts if isinstance(facts, date) and not isinstance(facts, datetime) else facts.date()
        out["date"].add((d.month, d.day, d.year))
    elif isinstance(facts, str):
        found = _values(facts)
        for kind in out:
            out[kind] |= found[kind]
        try:
            d = datetime.fromisoformat(facts.replace("Z", "+00:00"))
            out["date"].add((d.month, d.day, d.year))
        except ValueError:
            pass
    return out


def _known(value_kind: str, value: Any, known: set) -> bool:
    if value_kind == "date" and value[2] is None:
        return any((k[0], k[1]) == (value[0], value[1]) for k in known)
    return value in known


def _show(kind: str, value: Any) -> str:
    if kind == "amount":
        return money(value)
    if kind == "date":
        return f"{value[2] or '????'}-{value[0]:02d}-{value[1]:02d}"
    return str(value)


# The check -------------------------------------------------------------------------------

def check_grounding(reply: str, evidence: list[Evidence], context: CustomerContext | None) -> Grounding:
    reasons: list[str] = []
    cited = list(dict.fromkeys(CITATION.findall(reply)))
    evidence_ids = {e.chunk_id for e in evidence}

    available_ctx = set()
    if context is not None:
        for name, attr in CTX_SYSTEMS.items():
            if getattr(context, attr) and name not in context.unavailable:
                available_ctx.add(f"ctx:{name}")
    if not cited:
        reasons.append("the draft cites nothing")
    for c in cited:
        if c.startswith("ctx:"):
            if c not in available_ctx:
                reasons.append(f"cites {c}, but those customer records were not fetched")
        elif c not in evidence_ids:
            reasons.append(f"cites [{c}], which was not among the retrieved evidence")

    known = _context_values(context.model_dump() if context else {})
    for ev in evidence:
        for kind, values in _values(ev.content).items():
            known[kind] |= values

    for sentence in filter(None, (s.strip() for s in _SENTENCE.split(reply))):
        values = _values(CITATION.sub("", sentence))
        if any(values.values()) and not CITATION.search(sentence):
            reasons.append(f"a factual sentence has no citation: {sentence[:120]!r}")
        for kind, found in values.items():
            for value in sorted(found, key=str):
                if not _known(kind, value, known[kind]):
                    reasons.append(f"{kind} {_show(kind, value)} is not in the customer's records "
                                   "or the evidence")

    return Grounding(passed=not reasons, reasons=list(dict.fromkeys(reasons)), citations=cited)


def context_facts(context: CustomerContext | None) -> dict[str, Any]:
    """The customer's records as the resolution model sees them: amounts also pre-formatted,
    so the model can copy them exactly."""
    if context is None or context.customer is None:
        return {"customer": "not identified in the CRM"}
    c = context.customer
    facts: dict[str, Any] = {
        "crm": {"customer_id": c.get("id"), "name": c.get("name"), "tier": c.get("tier"),
                "account_status": c.get("account_status"),
                "customer_since": str(c.get("created_at", ""))[:10]},
    }
    if context.subscription:
        s = context.subscription
        facts["subscription"] = {"plan": s.get("plan_code"), "status": s.get("status"),
                                 "seats": s.get("seats"),
                                 "current_period": f"{s.get('current_period_start')} to "
                                                   f"{s.get('current_period_end')}"}
    if context.invoices:
        facts["billing"] = {"invoices": [{
            "invoice": i["id"], "period": f"{i['period_start']} to {i['period_end']}",
            "amount": money(i["amount_cents"]), "amount_cents": i["amount_cents"],
            "status": i["status"],
            "charges": [{"charge": ch["id"], "amount": money(ch["amount_cents"]),
                         "amount_cents": ch["amount_cents"], "status": ch["status"],
                         "date": str(ch["created_at"])[:10],
                         **({"failure": ch["failure_code"]} if ch.get("failure_code") else {})}
                        for ch in i.get("charges", [])],
        } for i in context.invoices]}
        facts["billing"]["refunds"] = [{"refund": r["id"], "amount": money(r["amount_cents"]),
                                        "amount_cents": r["amount_cents"],
                                        "date": str(r["created_at"])[:10]} for r in context.refunds]
        facts["billing"]["open_chargebacks"] = len([c for c in context.chargebacks
                                                   if c.get("status") == "open"])
    if context.workspaces:
        facts["entitlements"] = {"workspaces": [{
            "workspace": w["id"], "name": w["name"], "status": w["status"],
            "suspended_reason": w.get("suspended_reason"),
            "users": [{"email": u.get("email"), "status": u.get("status"),
                       "mfa_enabled": u.get("mfa_enabled")} for u in w.get("users", [])],
        } for w in context.workspaces]}
    if context.unavailable:
        facts["unavailable_systems"] = sorted(context.unavailable)
    return facts
