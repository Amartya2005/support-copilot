"""Deterministic routing gates and the structured-output failure ladder."""

from __future__ import annotations

import json

import pytest

from copilot.graph.routing import gate_issue, gate_retrieval, gate_triage, knn_vote
from copilot.graph.state import CustomerContext, Issue, TriageOutput
from copilot.llm.config import ModelsConfig, RoleConfig, RoutingConfig
from copilot.llm.structured import StructuredLLM, StructuredOutputFailed, json_schema
from tests.fakes import ScriptedChat, triage_json

ROUTING = RoutingConfig.from_file("config/routing.yaml")


def issue(category="billing_dispute", area="billing", n=1) -> Issue:
    return Issue(id=n, position=n, category=category, product_area=area, urgency="normal",
                 summary="something", search_query="something")


def test_knn_vote_majority_and_tie_break_by_nearest():
    vote = knn_vote([("a", "x"), ("b", "y"), ("c", "y"), ("d", "x")])
    assert vote.category == "x" and vote.share == 0.5      # tie: x has the nearest neighbour
    assert knn_vote([]).category is None


def test_security_beats_everything():
    esc = gate_triage([issue(), issue("security", "access", 2)], None, ROUTING)
    assert (esc.code, esc.queue) == ("security", "security")


def test_multi_issue_and_low_confidence():
    # Several issues are worked in parallel, not escalated (milestone 5).
    assert gate_triage([issue(), issue("product_error", "dashboard", 2)], None, ROUTING) is None
    # The neighbours agree with one of the issues: no reason for doubt.
    product = knn_vote([(str(i), "product_error") for i in range(5)])
    assert gate_triage([issue(), issue("product_error", "dashboard", 2)], product, ROUTING) is None
    disagree = knn_vote([(str(i), "general_question") for i in range(5)])
    assert gate_triage([issue()], disagree, ROUTING).code == "low_confidence"
    weak = knn_vote([("1", "general_question"), ("2", "access_problem"), ("3", "product_error")])
    assert gate_triage([issue()], weak, ROUTING) is None    # a split vote is not evidence


def test_issue_gate_holds_only_that_issue():
    nobody = CustomerContext(customer_id=None)
    held = gate_issue(issue(n=3), nobody, ROUTING)
    assert held.code == "customer_not_identified" and held.issue_ids == [3]
    assert gate_issue(issue("general_question", "general"), nobody, ROUTING) is None
    down = CustomerContext(customer_id="C-1", customer={"id": "C-1"}, unavailable={"subs": "503"})
    assert gate_issue(issue(), down, ROUTING).code == "system_unavailable"
    # A product question does not depend on the subscription system.
    assert gate_issue(issue("product_error", "dashboard"), down, ROUTING) is None


def test_retrieval_gate():
    assert gate_retrieval(0.1, ROUTING).code == "weak_evidence"
    assert gate_retrieval(0.1, ROUTING, issue_id=7).issue_ids == [7]
    assert gate_retrieval(0.9, ROUTING) is None


def llm(chat: ScriptedChat, fallback: str | None = "big") -> StructuredLLM:
    return StructuredLLM(chat, ModelsConfig(roles={"triage": RoleConfig(model="small", fallback=fallback)}))


async def test_ladder_primary_ok():
    chat = ScriptedChat({"small": [triage_json("general_question", "general")]})
    result = await llm(chat).call("triage", [{"role": "user", "content": "hi"}], TriageOutput)
    assert not result.fallback_used and not result.repaired


async def test_ladder_repair_then_fallback_then_fail():
    chat = ScriptedChat({"small": ["{", triage_json("general_question", "general")]})
    result = await llm(chat).call("triage", [{"role": "user", "content": "hi"}], TriageOutput)
    assert result.repaired and result.model == "small"
    assert "not valid JSON" in chat.calls[1][1][-1]["content"]

    chat = ScriptedChat({"small": ["{", "{"], "big": ["[]", json.dumps({"issues": []})]})
    with pytest.raises(StructuredOutputFailed) as info:
        await llm(chat).call("triage", [{"role": "user", "content": "hi"}], TriageOutput)
    assert [c.kind for c in info.value.calls] == ["primary", "repair", "fallback", "fallback_repair"]


async def test_ladder_without_fallback_stops_after_repair():
    chat = ScriptedChat({"small": ["{", "{"]})
    with pytest.raises(StructuredOutputFailed) as info:
        await llm(chat, fallback=None).call("triage", [{"role": "user", "content": "x"}], TriageOutput)
    assert len(info.value.calls) == 2


def test_json_schema_has_no_refs():
    assert "$ref" not in json.dumps(json_schema(TriageOutput))
