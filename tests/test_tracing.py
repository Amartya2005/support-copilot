"""Tracing to Langfuse (milestone 6): what a case run sends, masked, and that a Langfuse that is
down costs nothing but spans. A recording transport stands in for the Langfuse server."""

from __future__ import annotations

import base64
import gzip
import json

import httpx
import pytest

from copilot import tracing
from copilot.llm.config import Pricing, TokenPrice
from tests.fakes import duplicate_charge_reply, refund_reply, triage_json
from tests.scenarios import build_customer
from tests.test_graph import DUPLICATE_QUERY, DUPLICATE_TEXT, MAYA, RESOLUTION, TRIAGE, new_ticket


class Langfuse:
    """Records what the tracer sends; answers with `status`."""

    def __init__(self, status: int = 200) -> None:
        self.status = status
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(self.status, json={})

    @staticmethod
    def _content(r: httpx.Request) -> bytes:
        return gzip.decompress(r.content) if r.headers.get("content-encoding") == "gzip" else r.content

    def bodies(self, path: str) -> list:
        return [json.loads(self._content(r)) for r in self.requests if r.url.path == path]

    def spans(self) -> list[dict]:
        found = []
        for body in self.bodies("/api/public/otel/v1/traces"):
            for rs in body["resourceSpans"]:
                for ss in rs["scopeSpans"]:
                    for s in ss["spans"]:
                        attrs = {a["key"]: next(iter(a["value"].values())) for a in s["attributes"]}
                        found.append({**s, "attrs": attrs})
        return found

    def scores(self) -> list[dict]:
        return [s for body in self.bodies("/api/public/scores") for s in body]

    def raw(self) -> str:
        return "".join(self._content(r).decode() for r in self.requests)


@pytest.fixture
async def langfuse(api, runner):
    """A LangfuseTracer installed for the test (after the API's start-up installed its own)."""
    server = Langfuse()
    t = tracing.install(tracing.LangfuseTracer(
        host="http://langfuse", public_key="pk-lf-test", secret_key="sk-lf-test",
        public_url="http://langfuse.local", project_id="copilot", environment="test",
        flush_seconds=60, transport=httpx.MockTransport(server)))
    yield server, t
    await t.aclose()
    tracing.install(tracing.Tracer())


async def test_a_case_run_is_one_trace_with_node_spans_and_generations(api, runner, chat, app_conn,
                                                                       langfuse):
    server, t = langfuse
    tid = await new_ticket(api)
    chat.add(TRIAGE, triage_json("billing_dispute", "billing", query=DUPLICATE_QUERY))
    chat.add(RESOLUTION, duplicate_charge_reply)

    result = await runner.run(tid)   # flushes at the end of the run
    assert result["outcome"] == "draft_ready"

    run = app_conn.execute("SELECT * FROM support.case_runs WHERE ticket_id = %s", [tid]).fetchone()
    assert run["trace_id"] and len(run["trace_id"]) == 32
    spans = server.spans()
    assert spans and {s["traceId"] for s in spans} == {run["trace_id"]}

    [root] = [s for s in spans if "parentSpanId" not in s]
    assert root["name"] == "case_run"
    assert root["attrs"]["session.id"] == f"T-{tid:06d}"
    assert root["attrs"]["langfuse.trace.name"] == "case_run"
    assert root["attrs"]["langfuse.environment"] == "test"

    by_name = {s["name"]: s for s in spans}
    for node in result["route"]:
        assert node in by_name, f"no span for {node}"
        assert by_name[node]["attrs"]["langfuse.observation.type"] == "span"
    assert by_name["triage"]["parentSpanId"] == root["spanId"]

    gen = by_name["triage.primary"]
    assert gen["attrs"]["langfuse.observation.type"] == "generation"
    assert gen["parentSpanId"] == by_name["triage"]["spanId"]
    assert gen["attrs"]["langfuse.observation.model.name"] == TRIAGE
    assert gen["attrs"]["langfuse.observation.prompt.name"] == "triage"
    assert gen["attrs"]["langfuse.observation.prompt.version"] == "1"
    usage = json.loads(gen["attrs"]["langfuse.observation.usage_details"])
    assert usage["input"] > 0 and usage["total"] == usage["input"] + usage["output"]
    assert "total" in json.loads(gen["attrs"]["langfuse.observation.cost_details"])
    assert json.loads(gen["attrs"]["langfuse.observation.input"])[0]["role"] == "system"
    assert by_name["resolution.primary"]["attrs"]["langfuse.observation.prompt.version"] == "4"

    retrieval = by_name["hybrid_search"]
    assert retrieval["parentSpanId"] == by_name["retrieve"]["spanId"]
    chunks = json.loads(retrieval["attrs"]["langfuse.observation.output"])
    assert chunks and all({"chunk_id", "score"} <= set(c) for c in chunks)

    [grounding] = [s for s in server.scores() if s["name"] == "grounding_passed"]
    assert grounding["value"] == 1 and grounding["dataType"] == "BOOLEAN"
    assert grounding["traceId"] == run["trace_id"]
    assert grounding["observationId"] == by_name["grounding_check"]["spanId"]

    # Headers Langfuse's OTLP endpoint requires.
    sent = server.requests[0]
    assert sent.headers["authorization"] == "Basic " + base64.b64encode(b"pk-lf-test:sk-lf-test").decode()
    assert sent.headers["x-langfuse-ingestion-version"] == "4"

    # The audit trail carries the trace, and the ticket detail links to it.
    traced = app_conn.execute("SELECT event_type, actor_id, trace_id FROM audit.events "
                              "WHERE ticket_id = %s AND actor_id <> 'intake'", [tid]).fetchall()
    assert {r["trace_id"] for r in traced} == {run["trace_id"]}, traced
    received = app_conn.execute("SELECT trace_id FROM audit.events WHERE ticket_id = %s AND "
                                "event_type = 'received'", [tid]).fetchone()
    assert received["trace_id"] is None, "intake happened outside the run"
    detail = (await api.get(f"/v1/tickets/{tid}")).json()
    assert detail["runs"][0]["trace_url"] == f"http://langfuse.local/project/copilot/traces/{run['trace_id']}"


async def test_personal_data_never_reaches_langfuse(api, runner, chat, langfuse):
    server, _ = langfuse
    tid = await new_ticket(api, message=DUPLICATE_TEXT + ". Call me on +1 415 555 0132 or write to "
                                        "maya.private@home.example, card 4111 1111 1111 1111.")
    chat.add(TRIAGE, triage_json("billing_dispute", "billing", query=DUPLICATE_QUERY))
    chat.add(RESOLUTION, duplicate_charge_reply)
    await runner.run(tid)

    raw = server.raw()
    assert "triage.primary" in raw, "the model calls were traced"
    for secret in (MAYA, "maya.private@home.example", "415 555 0132", "4111 1111 1111 1111"):
        assert secret not in raw
    assert "<EMAIL_ADDRESS>" in raw and "<PHONE_NUMBER>" in raw and "<CREDIT_CARD>" in raw


async def test_approval_verdict_is_scored_and_the_resume_joins_the_trace(api, runner, chat, owner,
                                                                          app_conn, sign_in, langfuse):
    server, t = langfuse
    s = build_customer(owner, tier="enterprise")
    tid = await new_ticket(api, email=s.email, message=DUPLICATE_TEXT)
    chat.add(TRIAGE, triage_json("billing_dispute", "billing", query=DUPLICATE_QUERY))
    chat.add(RESOLUTION, refund_reply())
    assert (await runner.run(tid))["outcome"] == "awaiting_approval"
    [a] = app_conn.execute("SELECT id FROM support.approvals WHERE ticket_id = %s", [tid]).fetchall()
    _, headers = await sign_in(["billing_approver"])

    r = await api.post(f"/v1/approvals/{a['id']}/decision", headers=headers,
                       json={"decision": "approve", "comment": "Checked in billing."})
    assert r.status_code == 200, r.text
    assert (await runner.resume(tid))["outcome"] == "resolved"
    await t.flush()

    trace_id = app_conn.execute("SELECT trace_id FROM support.case_runs WHERE ticket_id = %s",
                                [tid]).fetchone()["trace_id"]
    [verdict] = [sc for sc in server.scores() if sc["name"] == "approval_verdict"]
    assert verdict == {**verdict, "traceId": trace_id, "value": "approved", "dataType": "CATEGORICAL"}
    roots = [sp["name"] for sp in server.spans() if "parentSpanId" not in sp and sp["traceId"] == trace_id]
    assert roots == ["case_run", "case_resume"]
    paused = [sp for sp in server.spans() if sp["name"] == "await_approval"]
    assert any("langfuse.observation.metadata.paused" in sp["attrs"] for sp in paused)
    assert not any(sp["attrs"].get("langfuse.observation.level") == "ERROR" for sp in paused)

    timings = app_conn.execute("SELECT node, status FROM support.node_timings WHERE ticket_id = %s "
                               "AND node = 'await_approval' ORDER BY id", [tid]).fetchall()
    assert [r["status"] for r in timings] == ["paused", "ok"]


async def test_langfuse_down_costs_spans_not_tickets(api, runner, chat, langfuse):
    server, t = langfuse
    server.status = 503
    tid = await new_ticket(api)
    chat.add(TRIAGE, triage_json("billing_dispute", "billing", query=DUPLICATE_QUERY))
    chat.add(RESOLUTION, duplicate_charge_reply)

    assert (await runner.run(tid))["outcome"] == "draft_ready"
    assert server.requests and t.dropped > 0


async def test_without_langfuse_nothing_is_traced(api, runner, chat, app_conn):
    assert not tracing.tracer().enabled
    tid = await new_ticket(api)
    chat.add(TRIAGE, triage_json("billing_dispute", "billing", query=DUPLICATE_QUERY))
    chat.add(RESOLUTION, duplicate_charge_reply)
    await runner.run(tid)
    assert app_conn.execute("SELECT trace_id FROM support.case_runs WHERE ticket_id = %s",
                            [tid]).fetchone()["trace_id"] is None
    assert app_conn.execute("SELECT count(*) AS n FROM audit.events WHERE ticket_id = %s AND "
                            "trace_id IS NOT NULL", [tid]).fetchone()["n"] == 0
    detail = (await api.get(f"/v1/tickets/{tid}")).json()
    assert detail["runs"][0]["trace_url"] is None


async def test_every_node_is_timed_and_every_call_priced(api, runner, chat, app_conn):
    tid = await new_ticket(api)
    chat.add(TRIAGE, triage_json("billing_dispute", "billing", query=DUPLICATE_QUERY))
    chat.add(RESOLUTION, duplicate_charge_reply)
    result = await runner.run(tid)

    timings = app_conn.execute("SELECT node, status, duration_ms, issue_id FROM support.node_timings "
                               "WHERE ticket_id = %s ORDER BY id", [tid]).fetchall()
    # issue_done hands the branch back without adding to the route.
    assert [r["node"] for r in timings if r["node"] != "issue_done"] == result["route"]
    assert all(r["status"] == "ok" and r["duration_ms"] >= 0 for r in timings)
    assert {r["issue_id"] is not None for r in timings if r["node"] == "retrieve"} == {True}
    calls = app_conn.execute("SELECT compute_ms, gpu_cost_usd, api_cost_usd FROM support.model_calls "
                             "WHERE ticket_id = %s", [tid]).fetchall()
    assert calls and all(c["compute_ms"] is not None and c["api_cost_usd"] > 0 for c in calls)


def test_reference_prices():
    p = Pricing(gpu_hour_usd=0.72, tokens={"m": TokenPrice(input=0.10, output=0.40)})
    assert p.gpu_cost(5_000) == pytest.approx(0.001)            # 5 GPU-seconds at $0.72/h
    assert p.api_cost("m", 1_000_000, 500_000) == pytest.approx(0.30)
    assert p.api_cost("unknown", 10, 10) == 0.0
    assert p.gpu_cost(None) == 0.0


def test_ollama_compute_time_is_its_own_durations():
    from copilot.llm.backends import _ns_to_ms

    assert _ns_to_ms(120_000_000, 880_000_000) == 1000
    assert _ns_to_ms(None, None) is None
