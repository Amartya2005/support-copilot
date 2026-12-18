"""The case graph end to end: real Postgres, real simulated systems, scripted models."""

from __future__ import annotations

import httpx
import pytest
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

from copilot.adapters import build_adapters
from copilot.db import open_pool
from copilot.graph.deps import Deps, load_prompts
from copilot.graph.runner import CaseRunner
from copilot.intake.sla import SlaPolicy
from copilot.llm.backends import ModelUnavailable
from copilot.llm.config import ModelsConfig, RoutingConfig
from copilot.llm.structured import StructuredLLM
from copilot.mock_systems.faults import FaultConfig
from tests.conftest import unique_email
from tests.fakes import (
    HashEmbedder,
    OverlapReranker,
    ScriptedChat,
    duplicate_charge_reply,
    invented_amount_reply,
    triage_json,
)

TRIAGE, FALLBACK, RESOLUTION = "qwen3.5:4b", "qwen3.5:9b", "qwen3.5:9b"
MAYA = "maya.okafor@northwind.example"
DUPLICATE_TEXT = "I was charged twice for this month's invoice, please refund the duplicate charge"
DUPLICATE_QUERY = "duplicate charge charged twice refund invoice"


@pytest.fixture
async def chat() -> ScriptedChat:
    return ScriptedChat()


@pytest.fixture
async def runner(settings, systems, kb, chat):
    systems_app, _ = systems
    deps = Deps(
        settings=settings,
        pool=await open_pool(settings.database_url),
        adapters=build_adapters(settings, transport=httpx.ASGITransport(app=systems_app),
                                backoff_multiplier=0),
        llm=StructuredLLM(chat, ModelsConfig.from_file(settings.models_config_path)),
        embedder=HashEmbedder(),
        reranker=OverlapReranker(),
        routing=RoutingConfig.from_file(settings.routing_config_path),
        sla=SlaPolicy.from_file(settings.sla_config_path),
        prompts=load_prompts(settings.prompts_dir),
    )
    async with AsyncPostgresSaver.from_conn_string(settings.database_url) as saver:
        yield CaseRunner(deps, saver)
    await deps.aclose()


@pytest.fixture(autouse=True)
def _clear_faults(faults):
    faults.clear()
    yield
    faults.clear()


async def new_ticket(api, email: str = MAYA, message: str = DUPLICATE_TEXT,
                     subject: str = "Charged twice") -> int:
    r = await api.post("/v1/intake/web-form", json={"email": email, "subject": subject,
                                                    "message": message})
    assert r.status_code == 202, r.text
    return r.json()["ticket_id"]


def events(app_conn, ticket_id: int) -> list[dict]:
    return app_conn.execute("SELECT event_type, actor_id, payload FROM audit.events "
                            "WHERE ticket_id = %s ORDER BY seq", [ticket_id]).fetchall()


def ticket(app_conn, ticket_id: int) -> dict:
    return app_conn.execute("SELECT * FROM support.tickets WHERE id = %s", [ticket_id]).fetchone()


# Happy path ------------------------------------------------------------------------------

async def test_duplicate_charge_gets_a_grounded_draft(api, runner, chat, app_conn):
    tid = await new_ticket(api)
    chat.add(TRIAGE, triage_json("billing_dispute", "billing", query=DUPLICATE_QUERY))
    chat.add(RESOLUTION, duplicate_charge_reply)

    result = await runner.run(tid)

    assert result["outcome"] == "draft_ready", result
    assert result["route"] == ["load_case", "triage", "customer_context", "retrieve", "resolve",
                               "grounding_check", "save_draft"]
    t = ticket(app_conn, tid)
    assert t["status"] == "draft_ready"

    draft = app_conn.execute("SELECT * FROM support.drafts WHERE ticket_id = %s", [tid]).fetchone()
    assert "ctx:billing" in draft["citations"]
    assert any(c.startswith("policies/refund-policy") for c in draft["citations"])
    assert draft["grounding"]["passed"] is True
    assert draft["model"] == RESOLUTION and draft["prompt_version"] == "resolution.v1"

    kinds = [e["event_type"] for e in events(app_conn, tid)]
    assert kinds == ["received", "classified", "context_fetched", "retrieved",
                     "grounding_checked", "drafted"]
    drafted = events(app_conn, tid)[-1]["payload"]
    assert drafted["document_versions"], "the draft records which article versions it relied on"
    assert app_conn.execute("SELECT * FROM audit.verify_chain(%s)", [f"ticket:{tid}"]).fetchall() == []

    evidence = app_conn.execute(
        "SELECT e.* FROM support.issue_evidence e JOIN support.issues i ON i.id = e.issue_id "
        "WHERE i.ticket_id = %s ORDER BY rank", [tid]).fetchall()
    assert evidence and any(e["is_policy"] for e in evidence)
    calls = app_conn.execute("SELECT node, kind, ok FROM support.model_calls WHERE ticket_id = %s "
                             "ORDER BY id", [tid]).fetchall()
    assert [(c["node"], c["kind"], c["ok"]) for c in calls] == [("triage", "primary", True),
                                                                 ("resolve", "primary", True)]
    run = app_conn.execute("SELECT * FROM support.case_runs WHERE ticket_id = %s", [tid]).fetchone()
    assert run["status"] == "completed" and run["outcome"] == "draft_ready"

    detail = (await api.get(f"/v1/tickets/{tid}")).json()
    assert detail["status"] == "draft_ready" and len(detail["drafts"]) == 1
    assert "[" not in detail["drafts"][0]["reply"] and "[ctx:billing]" in detail["drafts"][0]["body"]

    # The resolution prompt carried the ticket as delimited data and the customer's records.
    prompt = chat.calls[-1][1][-1]["content"]
    assert "<ticket>" in prompt and '"invoices"' in prompt and "INV-" in prompt


async def test_second_job_for_unchanged_draft_ready_ticket_is_skipped(api, runner, chat):
    tid = await new_ticket(api)
    chat.add(TRIAGE, triage_json("billing_dispute", "billing", query=DUPLICATE_QUERY))
    chat.add(RESOLUTION, duplicate_charge_reply)
    assert (await runner.run(tid))["outcome"] == "draft_ready"
    assert (await runner.run(tid)) == {"skipped": "draft_ready, no new message"}


# Escalations -----------------------------------------------------------------------------

async def test_security_goes_straight_to_the_security_queue(api, runner, chat, app_conn):
    tid = await new_ticket(api, message="Someone logged into our account from an unknown country "
                                        "and changed the admin email, I think we were hacked")
    chat.add(TRIAGE, triage_json("security", "access", urgency="high",
                                 summary="possible account takeover"))
    result = await runner.run(tid)

    assert result["outcome"] == "escalated"
    assert result["route"] == ["load_case", "triage", "escalate"]
    t = ticket(app_conn, tid)
    assert (t["status"], t["queue"], t["priority"]) == ("escalated", "security", "urgent")
    detail = (await api.get(f"/v1/tickets/{tid}")).json()
    assert detail["queue"] == "security" and "takeover" in detail["escalation_reason"]
    assert chat.models_called() == [TRIAGE], "no draft is written for a security issue"
    note = app_conn.execute("SELECT body FROM support.messages WHERE ticket_id = %s AND "
                            "direction = 'internal'", [tid]).fetchone()
    assert "possible account takeover" in note["body"]
    esc = events(app_conn, tid)[-1]
    assert esc["event_type"] == "escalated" and esc["payload"]["code"] == "security"


async def test_multi_issue_ticket_is_escalated_until_fan_out(api, runner, chat, app_conn):
    tid = await new_ticket(api, message=DUPLICATE_TEXT + ". Also the dashboard shows DASH-500.")
    second = {"category": "product_error", "product_area": "dashboard", "urgency": "normal",
              "summary": "dashboard error", "search_query": "dashboard DASH-500"}
    chat.add(TRIAGE, triage_json("billing_dispute", "billing", query=DUPLICATE_QUERY, extra=[second]))
    await runner.run(tid)
    assert events(app_conn, tid)[-1]["payload"]["code"] == "multi_issue"
    issues = app_conn.execute("SELECT status FROM support.issues WHERE ticket_id = %s", [tid]).fetchall()
    assert [i["status"] for i in issues] == ["escalated", "escalated"]


async def test_triage_disagreeing_with_labelled_examples_is_low_confidence(api, runner, chat, app_conn):
    tid = await new_ticket(api, message="I was charged twice for this month's invoice, please refund "
                                        "one of them")
    chat.add(TRIAGE, triage_json("general_question", "general"))
    await runner.run(tid)
    esc = events(app_conn, tid)[-1]["payload"]
    assert esc["code"] == "low_confidence", esc
    classified = next(e for e in events(app_conn, tid) if e["event_type"] == "classified")
    assert classified["payload"]["knn"]["category"] == "billing_dispute"


async def test_billing_down_escalates_without_guessing(api, runner, chat, app_conn, faults):
    tid = await new_ticket(api)
    faults.set("billing", FaultConfig(error_rate=1.0))
    chat.add(TRIAGE, triage_json("billing_dispute", "billing", query=DUPLICATE_QUERY))
    result = await runner.run(tid)
    assert result["route"][-1] == "escalate"
    esc = events(app_conn, tid)[-1]["payload"]
    assert esc["code"] == "system_unavailable" and "billing" in esc["reason"]
    fetched = next(e for e in events(app_conn, tid) if e["event_type"] == "context_fetched")
    assert "billing" in fetched["payload"]["unavailable"]
    assert RESOLUTION not in chat.models_called()[1:]


async def test_unknown_sender_with_account_question(api, runner, chat, app_conn):
    tid = await new_ticket(api, email=unique_email("stranger"))
    chat.add(TRIAGE, triage_json("billing_dispute", "billing", query=DUPLICATE_QUERY))
    await runner.run(tid)
    assert events(app_conn, tid)[-1]["payload"]["code"] == "customer_not_identified"


async def test_weak_evidence_is_escalated(api, runner, chat, app_conn):
    tid = await new_ticket(api, message="The dashboard shows error DASH-500 when I open a report")
    chat.add(TRIAGE, triage_json("product_error", "dashboard", query="zebra quantum marmalade"))
    await runner.run(tid)
    esc = events(app_conn, tid)[-1]["payload"]
    assert esc["code"] == "weak_evidence", esc


async def test_escalated_ticket_is_not_reprocessed(api, runner, chat):
    tid = await new_ticket(api, email=unique_email("stranger"))
    chat.add(TRIAGE, triage_json("billing_dispute", "billing", query=DUPLICATE_QUERY))
    await runner.run(tid)
    assert await runner.run(tid) == {"skipped": "escalated"}


# Grounding -------------------------------------------------------------------------------

async def test_invented_amount_is_caught_and_redrafted(api, runner, chat, app_conn):
    tid = await new_ticket(api)
    chat.add(TRIAGE, triage_json("billing_dispute", "billing", query=DUPLICATE_QUERY))
    chat.add(RESOLUTION, invented_amount_reply, duplicate_charge_reply)
    result = await runner.run(tid)

    assert result["outcome"] == "draft_ready"
    assert result["route"].count("resolve") == 2
    kinds = [e["event_type"] for e in events(app_conn, tid)]
    assert kinds.count("grounding_checked") == 2 and "retried" in kinds
    first = next(e for e in events(app_conn, tid) if e["event_type"] == "grounding_checked")
    assert first["payload"]["passed"] is False
    assert any("$5,000.00" in r for r in first["payload"]["reasons"])
    retry_prompt = chat.calls[-1][1][-1]["content"]
    assert "<grounding_feedback>" in retry_prompt and "$5,000.00" in retry_prompt
    body = app_conn.execute("SELECT body FROM support.drafts WHERE ticket_id = %s", [tid]).fetchone()
    assert "5,000" not in body["body"]


async def test_draft_that_fails_grounding_twice_goes_to_a_person(api, runner, chat, app_conn):
    tid = await new_ticket(api)
    chat.add(TRIAGE, triage_json("billing_dispute", "billing", query=DUPLICATE_QUERY))
    chat.add(RESOLUTION, invented_amount_reply, invented_amount_reply)
    result = await runner.run(tid)
    assert result["outcome"] == "escalated"
    assert events(app_conn, tid)[-1]["payload"]["code"] == "grounding_failed"
    assert app_conn.execute("SELECT count(*) AS n FROM support.drafts WHERE ticket_id = %s",
                            [tid]).fetchone()["n"] == 0


# Model failures --------------------------------------------------------------------------

async def test_triage_falls_back_to_the_larger_model(api, runner, chat, app_conn):
    tid = await new_ticket(api)
    chat.add(TRIAGE, "not json at all", '{"issues": []}')
    chat.add(FALLBACK, triage_json("billing_dispute", "billing", query=DUPLICATE_QUERY))
    chat.add(RESOLUTION, duplicate_charge_reply)
    result = await runner.run(tid)
    assert result["outcome"] == "draft_ready"
    kinds = [e["event_type"] for e in events(app_conn, tid)]
    assert "fallback_used" in kinds
    calls = app_conn.execute("SELECT kind, ok FROM support.model_calls WHERE ticket_id = %s AND "
                             "node = 'triage' ORDER BY id", [tid]).fetchall()
    assert [(c["kind"], c["ok"]) for c in calls] == [("primary", False), ("repair", False),
                                                     ("fallback", True)]
    # The repair attempt showed the model what was wrong.
    assert "failed validation" in chat.calls[1][1][-1]["content"]


async def test_triage_that_never_validates_is_escalated(api, runner, chat, app_conn):
    tid = await new_ticket(api)
    chat.add(TRIAGE, "nope", "still nope")
    chat.add(FALLBACK, '{"issues": [{"category": "weather"}]}', "{}")
    result = await runner.run(tid)
    assert result["outcome"] == "escalated"
    assert events(app_conn, tid)[-1]["payload"]["code"] == "triage_failed"
    assert ticket(app_conn, tid)["status"] == "escalated"


async def test_crashed_run_resumes_from_its_checkpoint(api, runner, chat, app_conn):
    tid = await new_ticket(api)
    chat.add(TRIAGE, triage_json("billing_dispute", "billing", query=DUPLICATE_QUERY))
    chat.add(RESOLUTION, ModelUnavailable("resolution server down"))
    with pytest.raises(ModelUnavailable):
        await runner.run(tid)
    run = app_conn.execute("SELECT * FROM support.case_runs WHERE ticket_id = %s", [tid]).fetchone()
    assert run["status"] == "started" and "resolution server down" in run["error"]

    chat.add(RESOLUTION, duplicate_charge_reply)
    result = await runner.run(tid)
    assert result["resumed"] is True and result["outcome"] == "draft_ready"
    assert chat.models_called().count(TRIAGE) == 1, "triage is not repeated after a crash"
    kinds = [e["event_type"] for e in events(app_conn, tid)]
    assert kinds.count("classified") == 1 and kinds.count("retrieved") == 1
    runs = app_conn.execute("SELECT count(*) AS n FROM support.case_runs WHERE ticket_id = %s",
                            [tid]).fetchone()
    assert runs["n"] == 1


async def test_retries_exhausted_hand_the_ticket_to_a_person(api, runner, chat, app_conn):
    tid = await new_ticket(api)
    chat.add(TRIAGE, ModelUnavailable("triage server down"))
    with pytest.raises(ModelUnavailable):
        await runner.run(tid)
    await runner.fail(tid, "ModelUnavailable: triage server down")
    t = ticket(app_conn, tid)
    assert t["status"] == "escalated" and "could not finish" in t["escalation_reason"]
    run = app_conn.execute("SELECT status FROM support.case_runs WHERE ticket_id = %s", [tid]).fetchone()
    assert run["status"] == "failed"
