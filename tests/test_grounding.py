"""The grounding check, in code: every value in a draft must come from somewhere."""

from __future__ import annotations

from datetime import datetime

from copilot.graph.grounding import check_grounding, context_facts, strip_citations
from copilot.graph.state import CustomerContext
from copilot.kb.search import Evidence

EVIDENCE = [
    Evidence(chunk_id="policies/refund-policy:2", document_id="policies/refund-policy",
             document_version="abc", doc_type="policy", title_path="Refund policy > Duplicates",
             content="Duplicate charges are refunded in full. Refunds up to $500.00 are automatic."),
    Evidence(chunk_id="billing/duplicate-charges:1", document_id="billing/duplicate-charges",
             document_version="def", doc_type="article", title_path="I was charged twice",
             content="Refunds take 5 to 10 business days to appear."),
]
CONTEXT = CustomerContext(
    customer_id="C-1001",
    customer={"id": "C-1001", "name": "Northwind", "tier": "business", "account_status": "active",
              "created_at": "2024-03-01T00:00:00+00:00"},
    subscription={"plan_code": "business", "status": "active", "seats": 8},
    invoices=[{"id": "INV-000006", "amount_cents": 20000, "status": "paid",
               "period_start": "2026-12-01", "period_end": "2026-12-31",
               "charges": [{"id": "ch-000011", "amount_cents": 20000, "status": "succeeded",
                            "created_at": datetime(2026, 12, 1, 9, 0)},
                           {"id": "ch-000012", "amount_cents": 20000, "status": "succeeded",
                            "created_at": datetime(2026, 12, 1, 9, 1)}]}],
)


def check(reply: str, context: CustomerContext | None = CONTEXT):
    return check_grounding(reply, EVIDENCE, context)


def test_grounded_reply_passes():
    g = check("Invoice INV-000006 was charged twice, $200.00 each time, on December 1 "
              "[ctx:billing]. Duplicates are refunded in full [policies/refund-policy:2].")
    assert g.passed, g.reasons
    assert g.citations == ["ctx:billing", "policies/refund-policy:2"]


def test_invented_amount_is_blocked_even_with_citations():
    g = check("We will refund $5,000.00 today [policies/refund-policy:2] [ctx:billing].")
    assert not g.passed
    assert any("$5,000.00" in r for r in g.reasons)


def test_amount_from_the_evidence_is_allowed():
    assert check("Refunds up to $500.00 are automatic [policies/refund-policy:2].").passed


def test_uncited_factual_sentence_fails():
    g = check("Thanks for writing [ctx:billing]. Invoice INV-000006 was charged twice.")
    assert not g.passed
    assert any("no citation" in r for r in g.reasons)


def test_reply_without_citations_fails():
    assert check("Sorry about that, we will look into it.").reasons == ["the draft cites nothing"]


def test_citing_unretrieved_chunk_or_unfetched_system_fails():
    g = check("See [billing/invoices:3]. Your workspace is fine [ctx:entitlements].")
    assert any("billing/invoices:3" in r for r in g.reasons)
    assert any("ctx:entitlements" in r for r in g.reasons)


def test_unknown_ids_dates_and_plans_fail():
    g = check("Invoice INV-999999 on 2025-02-03 under your enterprise plan [ctx:billing].")
    joined = " ".join(g.reasons)
    assert "INV-999999" in joined and "2025-02-03" in joined and "enterprise" in joined


def test_ctx_citation_needs_the_system_to_be_reachable():
    down = CONTEXT.model_copy(update={"invoices": [], "unavailable": {"billing": "HTTP 503"}})
    assert not check("Your invoice is paid [ctx:billing].", down).passed


def test_strip_citations_for_the_customer():
    assert strip_citations("Refunded in full [policies/refund-policy:2]. Done [ctx:billing].") == \
        "Refunded in full. Done."


def test_context_facts_preformat_amounts_and_handle_unknown_customer():
    facts = context_facts(CONTEXT)
    assert facts["billing"]["invoices"][0]["amount"] == "$200.00"
    assert facts["billing"]["invoices"][0]["charges"][1]["date"] == "2026-12-01"
    assert context_facts(None) == {"customer": "not identified in the CRM"}
