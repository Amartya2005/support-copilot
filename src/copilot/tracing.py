"""Tracing to Langfuse, over its OpenTelemetry endpoint.

One ticket is one Langfuse session; one case run is one trace (a run that pauses for an
approval and is resumed keeps its trace); every graph node is a span; every model call is a
generation with its prompt version, input, output, tokens, latency and notional cost;
retrieval spans carry the chunk IDs and scores. Grounding results and approver verdicts are
attached to the trace as scores.

Spans are built in-process and sent as OTLP/HTTP JSON to
`{LANGFUSE_HOST}/api/public/otel/v1/traces`, so there is no SDK to configure and no global
OpenTelemetry provider to fight with. Before anything leaves the process, every input,
output, metadata value and comment goes through the Presidio masker (copilot.masking).

Tracing is best-effort: a Langfuse that is down, slow or misconfigured costs dropped spans
and a log line, never a failed ticket. Sending happens in a background task, off the path of
the case graph. With LANGFUSE_HOST unset, the tracer is a no-op.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import gzip
import json
import logging
import secrets
import time
from collections.abc import AsyncIterator, Iterator
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Literal

import httpx

from copilot.masking import masker

log = logging.getLogger(__name__)

ObservationType = Literal["span", "generation", "event"]
ScoreType = Literal["NUMERIC", "BOOLEAN", "CATEGORICAL"]

QUEUE_LIMIT = 10_000     # observations waiting to be sent; beyond this they are dropped
BATCH_SIZE = 200
MAX_VALUE_CHARS = 20_000  # inputs and outputs are cut to this before masking and sending


def new_trace_id() -> str:
    return secrets.token_hex(16)


def new_span_id() -> str:
    return secrets.token_hex(8)


def ticket_session(ticket_id: int) -> str:
    """A ticket's Langfuse session: its reference, which staff already search by."""
    return f"T-{ticket_id:06d}"


@dataclass
class _Context:
    trace_id: str
    span_id: str | None
    session_id: str | None


_current: ContextVar[_Context | None] = ContextVar("copilot_trace", default=None)
_propagated: ContextVar[dict[str, Any] | None] = ContextVar("copilot_trace_attributes", default=None)


@contextlib.contextmanager
def propagate(attributes: dict[str, Any]) -> Iterator[None]:
    """Add these OTLP attributes to every span started inside the block (and in tasks it
    starts). The evaluation harness uses it to put each case's run into a Langfuse
    dataset experiment."""
    token = _propagated.set({**(_propagated.get() or {}), **attributes})
    try:
        yield
    finally:
        _propagated.reset(token)


def current_trace_id() -> str | None:
    """The trace this code runs in, when tracing is on. audit.record stores it on each event."""
    ctx = _current.get()
    return ctx.trace_id if ctx else None


def current_span_id() -> str | None:
    ctx = _current.get()
    return ctx.span_id if ctx else None


@dataclass
class Observation:
    trace_id: str
    span_id: str
    parent_id: str | None
    name: str
    type: ObservationType
    start_ns: int
    end_ns: int | None = None
    input: Any = None
    output: Any = None
    metadata: dict[str, Any] = field(default_factory=dict)
    level: str | None = None          # DEBUG | DEFAULT | WARNING | ERROR
    status_message: str | None = None
    # Generation fields.
    model: str | None = None
    model_parameters: dict[str, Any] | None = None
    usage: dict[str, int] | None = None
    cost: dict[str, float] | None = None
    prompt_name: str | None = None
    prompt_version: str | None = None
    # Trace-level fields, set on a run's root span.
    trace: dict[str, Any] | None = None
    # Raw OTLP attributes added to the span as they are, such as the langfuse.experiment.*
    # attributes that tie an evaluation run's traces to a dataset experiment.
    attributes: dict[str, Any] = field(default_factory=dict)

    def end(self, *, output: Any = None, level: str | None = None,
            status_message: str | None = None, **metadata: Any) -> None:
        if output is not None:
            self.output = output
        if level:
            self.level = level
        if status_message:
            self.status_message = status_message
        self.metadata.update(metadata)
        if self.end_ns is None:
            self.end_ns = time.time_ns()


class Tracer:
    """The no-op tracer, and the interface. LangfuseTracer sends what this one drops."""

    enabled = False
    public_url: str | None = None
    project_id: str | None = None

    def trace_url(self, trace_id: str | None) -> str | None:
        if not (self.enabled and trace_id and self.public_url and self.project_id):
            return None
        return f"{self.public_url.rstrip('/')}/project/{self.project_id}/traces/{trace_id}"

    # Spans ---------------------------------------------------------------------------------

    @contextlib.asynccontextmanager
    async def trace(self, *, trace_id: str | None, name: str, session_id: str | None,
                    input: Any = None, metadata: dict[str, Any] | None = None,
                    tags: list[str] | None = None) -> AsyncIterator[Observation | None]:
        """The root span of one invocation of a run. Code inside it, nodes and model calls
        included, is traced under trace_id."""
        if not self.enabled or not trace_id:
            yield None
            return
        obs = Observation(attributes=dict(_propagated.get() or {}),
                          trace_id=trace_id, span_id=new_span_id(), parent_id=None, name=name,
                          type="span", start_ns=time.time_ns(), input=input,
                          metadata=dict(metadata or {}),
                          trace={"name": name, "session_id": session_id, "tags": tags or []})
        token = _current.set(_Context(trace_id, obs.span_id, session_id))
        try:
            yield obs
        except BaseException as exc:
            _mark_failed(obs, exc)
            raise
        finally:
            _current.reset(token)
            obs.end()
            self._emit(obs)

    @contextlib.asynccontextmanager
    async def span(self, name: str, *, input: Any = None, type: ObservationType = "span",
                   **metadata: Any) -> AsyncIterator[Observation | None]:
        """A child of the current span. Outside a trace, or with tracing off, it yields None."""
        ctx = _current.get()
        if not self.enabled or ctx is None:
            yield None
            return
        obs = Observation(attributes=dict(_propagated.get() or {}),
                          trace_id=ctx.trace_id, span_id=new_span_id(), parent_id=ctx.span_id,
                          name=name, type=type, start_ns=time.time_ns(), input=input,
                          metadata=dict(metadata))
        token = _current.set(_Context(ctx.trace_id, obs.span_id, ctx.session_id))
        try:
            yield obs
        except BaseException as exc:
            _mark_failed(obs, exc)
            raise
        finally:
            _current.reset(token)
            obs.end()
            self._emit(obs)

    def generation(self, name: str, *, model: str, start_ns: int, end_ns: int,
                   input: Any, output: Any, usage: dict[str, int] | None = None,
                   cost: dict[str, float] | None = None,
                   model_parameters: dict[str, Any] | None = None,
                   prompt_name: str | None = None, prompt_version: str | None = None,
                   level: str | None = None, status_message: str | None = None,
                   **metadata: Any) -> str | None:
        """One finished model call, under the current span. Returns its observation id."""
        ctx = _current.get()
        if not self.enabled or ctx is None:
            return None
        obs = Observation(attributes=dict(_propagated.get() or {}),
                          trace_id=ctx.trace_id, span_id=new_span_id(), parent_id=ctx.span_id,
                          name=name, type="generation", start_ns=start_ns, end_ns=end_ns,
                          input=input, output=output, metadata=metadata, level=level,
                          status_message=status_message, model=model,
                          model_parameters=model_parameters, usage=usage, cost=cost,
                          prompt_name=prompt_name, prompt_version=prompt_version)
        self._emit(obs)
        return obs.span_id

    # Scores --------------------------------------------------------------------------------

    def score(self, name: str, value: float | str | bool, *, data_type: ScoreType,
              trace_id: str | None = None, observation_id: str | None = None,
              comment: str | None = None, metadata: dict[str, Any] | None = None) -> None:
        """A score on a trace (default: the current one), optionally on one observation."""
        ctx = _current.get()
        trace_id = trace_id or (ctx.trace_id if ctx else None)
        if not self.enabled or not trace_id:
            return
        if data_type == "BOOLEAN":
            value = 1 if value else 0
        self._emit_score({"id": new_trace_id(), "traceId": trace_id, "observationId": observation_id,
                          "name": name, "value": value, "dataType": data_type, "comment": comment,
                          "metadata": metadata or None,
                          "timestamp": _iso(time.time_ns())})

    # Plumbing ------------------------------------------------------------------------------

    def _emit(self, obs: Observation) -> None:
        pass

    def _emit_score(self, score: dict[str, Any]) -> None:
        pass

    async def flush(self) -> None:
        pass

    async def aclose(self) -> None:
        pass


def _mark_failed(obs: Observation, exc: BaseException) -> None:
    # LangGraph pauses a run for approval by raising: that is not an error.
    if exc.__class__.__name__ in {"GraphInterrupt", "NodeInterrupt", "ParentCommand"}:
        obs.metadata["paused"] = True
        return
    obs.level = "ERROR"
    obs.status_message = f"{exc.__class__.__name__}: {exc}"[:1000]


class LangfuseTracer(Tracer):
    enabled = True

    def __init__(self, *, host: str, public_key: str, secret_key: str,
                 public_url: str | None = None, project_id: str | None = None,
                 environment: str | None = None, release: str | None = None,
                 flush_seconds: float = 2.0, timeout: float = 10.0,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.host = host.rstrip("/")
        self.public_url = public_url or host
        self.project_id = project_id
        self.environment = environment
        self.release = release
        self._flush_seconds = flush_seconds
        auth = base64.b64encode(f"{public_key}:{secret_key}".encode()).decode()
        self._headers = {"Authorization": f"Basic {auth}", "x-langfuse-ingestion-version": "4",
                         "x-langfuse-public-key": public_key}
        self._client = httpx.AsyncClient(timeout=timeout, transport=transport)
        self._spans: list[Observation] = []
        self._scores: list[dict[str, Any]] = []
        self._task: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self.dropped = 0

    def _emit(self, obs: Observation) -> None:
        if len(self._spans) >= QUEUE_LIMIT:
            self.dropped += 1
            return
        self._spans.append(obs)
        self._ensure_loop()

    def _emit_score(self, score: dict[str, Any]) -> None:
        if len(self._scores) >= QUEUE_LIMIT:
            self.dropped += 1
            return
        self._scores.append(score)
        self._ensure_loop()

    def _ensure_loop(self) -> None:
        if self._task is None or self._task.done():
            with contextlib.suppress(RuntimeError):   # no running loop: the next flush sends
                self._task = asyncio.get_running_loop().create_task(self._loop())

    async def _loop(self) -> None:
        while self._spans or self._scores:
            await asyncio.sleep(self._flush_seconds)
            await self.flush()

    async def flush(self) -> None:
        async with self._lock:
            while self._spans or self._scores:
                spans, self._spans = self._spans[:BATCH_SIZE], self._spans[BATCH_SIZE:]
                scores, self._scores = self._scores[:BATCH_SIZE], self._scores[BATCH_SIZE:]
                try:
                    # Masking is CPU work (regex over every value): keep it off the event loop.
                    body, score_body = await asyncio.to_thread(self._encode, spans, scores)
                    if body is not None:
                        await self._post("/api/public/otel/v1/traces", body, gzipped=True)
                    if score_body is not None:
                        await self._post("/api/public/scores", score_body, gzipped=False)
                except Exception as exc:  # noqa: BLE001 - tracing must never break the caller
                    self.dropped += len(spans) + len(scores)
                    log.warning("langfuse: dropped %d spans and %d scores: %s",
                                len(spans), len(scores), exc)

    async def _post(self, path: str, body: bytes, *, gzipped: bool) -> None:
        headers = {**self._headers, "Content-Type": "application/json"}
        if gzipped:
            headers["Content-Encoding"] = "gzip"
        response = await self._client.post(self.host + path, content=body, headers=headers)
        if response.status_code >= 300 and response.status_code != 207:
            raise RuntimeError(f"{path}: HTTP {response.status_code} {response.text[:200]}")
        if response.status_code == 207:
            log.warning("langfuse: some scores were rejected: %s", response.text[:500])

    def _encode(self, spans: list[Observation],
                scores: list[dict[str, Any]]) -> tuple[bytes | None, bytes | None]:
        body = None
        if spans:
            payload = {"resourceSpans": [{
                "resource": {"attributes": _attrs({"service.name": "support-copilot"})},
                "scopeSpans": [{"scope": {"name": "copilot", "version": self.release or ""},
                                "spans": [self._otlp(s) for s in spans]}]}]}
            body = gzip.compress(json.dumps(payload, default=str).encode())
        score_body = None
        if scores:
            m = masker()
            clean = [{k: (m.value(v) if k in {"comment", "metadata"} else v)
                      for k, v in s.items() if v is not None} for s in scores]
            score_body = json.dumps(clean, default=str).encode()
        return body, score_body

    def _otlp(self, obs: Observation) -> dict[str, Any]:
        m = masker()
        a: dict[str, Any] = {"langfuse.observation.type": obs.type}
        if self.environment:
            a["langfuse.environment"] = self.environment
        if self.release:
            a["langfuse.release"] = self.release
        if obs.input is not None:
            a["langfuse.observation.input"] = _json(m.value(_cut(obs.input)))
        if obs.output is not None:
            a["langfuse.observation.output"] = _json(m.value(_cut(obs.output)))
        for key, value in obs.metadata.items():
            a[f"langfuse.observation.metadata.{key}"] = _json(m.value(value))
        if obs.level:
            a["langfuse.observation.level"] = obs.level
        if obs.status_message:
            a["langfuse.observation.status_message"] = m.text(obs.status_message)
        if obs.model:
            a["langfuse.observation.model.name"] = obs.model
        if obs.model_parameters:
            a["langfuse.observation.model.parameters"] = _json(obs.model_parameters)
        if obs.usage:
            a["langfuse.observation.usage_details"] = _json(obs.usage)
        if obs.cost:
            a["langfuse.observation.cost_details"] = _json(obs.cost)
        if obs.prompt_name:
            a["langfuse.observation.prompt.name"] = obs.prompt_name
        if obs.prompt_version:
            # Langfuse prompt versions are integers; ours are "triage.v1". Keep the name in
            # prompt.name and the number in prompt.version.
            number = obs.prompt_version.rsplit(".v", 1)[-1]
            if number.isdigit():
                a["langfuse.observation.prompt.version"] = int(number)
        if obs.trace:
            a["langfuse.trace.name"] = obs.trace["name"]
            if obs.trace.get("session_id"):
                a["session.id"] = obs.trace["session_id"]
            if obs.trace.get("tags"):
                a["langfuse.trace.tags"] = obs.trace["tags"]
            if obs.input is not None:
                a["langfuse.trace.input"] = a["langfuse.observation.input"]
            if obs.output is not None:
                a["langfuse.trace.output"] = a["langfuse.observation.output"]
            for key, value in obs.metadata.items():
                a[f"langfuse.trace.metadata.{key}"] = _json(m.value(value))
        for key, value in obs.attributes.items():
            a.setdefault(key, value)
        span: dict[str, Any] = {
            "traceId": obs.trace_id, "spanId": obs.span_id, "name": obs.name, "kind": 1,
            "startTimeUnixNano": str(obs.start_ns),
            "endTimeUnixNano": str(obs.end_ns or obs.start_ns),
            "attributes": _attrs(a),
            "status": {"code": 2, "message": a.get("langfuse.observation.status_message", "")}
            if obs.level == "ERROR" else {"code": 1},
        }
        if obs.parent_id:
            span["parentSpanId"] = obs.parent_id
        return span

    async def aclose(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
        await self.flush()
        await self._client.aclose()


def _cut(value: Any) -> Any:
    if isinstance(value, str) and len(value) > MAX_VALUE_CHARS:
        return value[:MAX_VALUE_CHARS] + " …[cut]"
    return value


def _json(value: Any) -> str:
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    return _cut(text)


def _iso(ns: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ns / 1e9)) + f".{ns % 10**9 // 10**6:03d}Z"


def _attrs(values: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for key, value in values.items():
        if isinstance(value, bool):
            v: dict[str, Any] = {"boolValue": value}
        elif isinstance(value, int):
            v = {"intValue": str(value)}
        elif isinstance(value, float):
            v = {"doubleValue": value}
        elif isinstance(value, list):
            v = {"arrayValue": {"values": [{"stringValue": str(x)} for x in value]}}
        else:
            v = {"stringValue": str(value)}
        out.append({"key": key, "value": v})
    return out


# The process's tracer ----------------------------------------------------------------------

_tracer: Tracer = Tracer()


def tracer() -> Tracer:
    return _tracer


def install(t: Tracer) -> Tracer:
    global _tracer
    _tracer = t
    return t


def from_settings(settings: Any) -> Tracer:
    """A LangfuseTracer when LANGFUSE_HOST and both keys are set, else the no-op tracer."""
    if not (settings.langfuse_host and settings.langfuse_public_key and settings.langfuse_secret_key):
        return Tracer()
    from copilot import __version__
    return LangfuseTracer(host=settings.langfuse_host, public_key=settings.langfuse_public_key,
                          secret_key=settings.langfuse_secret_key,
                          public_url=settings.langfuse_public_url,
                          project_id=settings.langfuse_project_id,
                          environment=settings.langfuse_environment, release=__version__)


@contextlib.contextmanager
def use_context(trace_id: str | None, session_id: str | None = None) -> Iterator[None]:
    """Run code inside an existing trace without opening a span (scores from the API)."""
    if not trace_id:
        yield
        return
    token = _current.set(_Context(trace_id, None, session_id))
    try:
        yield
    finally:
        _current.reset(token)
