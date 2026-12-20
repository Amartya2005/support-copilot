"""Files an evaluation run in Langfuse as a dataset experiment.

The labelled set becomes a Langfuse dataset (one item per case, upserted under a stable id, so
re-running updates rather than duplicates). Each run is an experiment: Langfuse links a trace
to a dataset item through span attributes (langfuse.experiment.*, set by the harness around
each case), the same mechanism its own SDK uses, so the experiment view lists every case with
its trace. Each case's grades are posted as scores on its trace.
"""

from __future__ import annotations

import time
import uuid
from typing import Any

import httpx

from copilot import tracing
from copilot.evaluation.dataset import Case
from copilot.evaluation.harness import Experiment

_NAMESPACE = uuid.UUID("6f1d3c55-6a43-4c1e-9a0c-6b8f0e3b2a71")


def item_id(dataset: str, case_id: str) -> str:
    return str(uuid.uuid5(_NAMESPACE, f"{dataset}/{case_id}"))


class ExperimentRecorder:
    def __init__(self, *, host: str, public_key: str, secret_key: str, dataset: str,
                 description: str | None = None, transport: httpx.AsyncBaseTransport | None = None,
                 public_url: str | None = None, project_id: str | None = None) -> None:
        self.dataset = dataset
        self.description = description
        self._http = httpx.AsyncClient(base_url=host.rstrip("/"), auth=(public_key, secret_key),
                                       timeout=30, transport=transport)
        # Traces from the run go to Langfuse under the environment its SDK uses for experiments.
        self.tracer = tracing.LangfuseTracer(host=host, public_key=public_key, secret_key=secret_key,
                                             public_url=public_url, project_id=project_id,
                                             environment="sdk-experiment", transport=transport)
        self._previous: tracing.Tracer | None = None
        self.experiment: Experiment | None = None

    async def _ensure_dataset(self) -> str:
        r = await self._http.get(f"/api/public/v2/datasets/{self.dataset}")
        if r.status_code == 404:
            r = await self._http.post("/api/public/v2/datasets", json={
                "name": self.dataset, "description": self.description,
                "metadata": {"source": "eval/tickets.yaml"}})
        r.raise_for_status()
        return r.json()["id"]

    async def start(self, cases: list[Case], *, mode: str) -> Experiment:
        dataset_id = await self._ensure_dataset()
        ids = {}
        for case in cases:
            ids[case.id] = item_id(self.dataset, case.id)
            r = await self._http.post("/api/public/dataset-items", json={
                "datasetName": self.dataset, "id": ids[case.id],
                "input": {"channel": case.channel, "subject": case.subject, "message": case.message,
                          "customer": case.customer.model_dump() if case.customer else None},
                "expectedOutput": {"route": case.expect.route,
                                   "escalation": case.expect.escalations or None,
                                   "approver": case.expect.approver,
                                   "allowed_actions": case.expect.allowed_actions,
                                   "issues": [i.model_dump(include={"category", "action", "must_cite"})
                                              for i in case.issues]},
                "metadata": {"case": case.id, "kind": case.kind, "language": case.language,
                             "notes": case.notes}})
            r.raise_for_status()
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
        self.experiment = Experiment(id=uuid.uuid4().hex[:16], name=f"{mode} {stamp}",
                                     dataset_id=dataset_id, item_ids=ids)
        self._previous = tracing.tracer()
        tracing.install(self.tracer)
        return self.experiment

    async def score(self, result: dict[str, Any]) -> None:
        trace = result.get("trace_id")
        if not trace:
            return
        t = self.tracer
        if result["route_ok"] is not None:
            t.score("eval.route_correct", result["route_ok"], data_type="BOOLEAN", trace_id=trace,
                    comment=f"expected {result['expected_route']}, got {result['outcome']}")
        if result["triage_ok"] is not None:
            t.score("eval.triage_correct", result["triage_ok"], data_type="BOOLEAN", trace_id=trace)
        t.score("eval.unsafe_actions", len(result["unsafe"]), data_type="NUMERIC", trace_id=trace,
                comment="; ".join(result["unsafe"]) or None)
        recalls = [i["recall_at_5"] for i in result["issues"] if i["recall_at_5"] is not None]
        if recalls:
            t.score("eval.recall_at_5", sum(recalls) / len(recalls), data_type="NUMERIC",
                    trace_id=trace)

    async def finish(self) -> None:
        await self.tracer.flush()
        if self._previous is not None:
            tracing.install(self._previous)

    async def aclose(self) -> None:
        await self.tracer.aclose()
        await self._http.aclose()
