"""Typed model calls: the Pydantic model is the output schema.

Failure ladder, from the design: one repair attempt that includes the validation error,
then the fallback model, then StructuredOutputFailed, which the graph routes to a person.
A model server that cannot be reached raises ModelUnavailable instead, so the job stays in
the queue and retries rather than escalating.
"""

from __future__ import annotations

import copy
import json
import time
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, ValidationError

from copilot import tracing
from copilot.llm.backends import ChatBackend, Completion
from copilot.llm.config import ModelsConfig, RoleConfig


@dataclass
class CallRecord:
    model: str
    kind: str          # primary | repair | fallback | fallback_repair
    ok: bool
    error: str | None
    input_tokens: int | None
    output_tokens: int | None
    duration_ms: int
    compute_ms: int | None = None   # model server's compute time; wall time if unreported
    gpu_cost_usd: float = 0.0       # notional: compute time at the reference GPU price
    api_cost_usd: float = 0.0       # what a hosted API would charge for the same tokens


class StructuredOutputFailed(Exception):
    def __init__(self, role: str, errors: list[str], calls: list[CallRecord]) -> None:
        super().__init__(f"{role}: no valid output after repair and fallback: {errors[-1]}")
        self.role = role
        self.errors = errors
        self.calls = calls


@dataclass
class StructuredResult[T: BaseModel]:
    value: T
    model: str
    calls: list[CallRecord] = field(default_factory=list)

    @property
    def fallback_used(self) -> bool:
        return any(c.kind.startswith("fallback") for c in self.calls)

    @property
    def repaired(self) -> bool:
        return any(c.kind.endswith("repair") and c.ok for c in self.calls)


def json_schema(output: type[BaseModel]) -> dict[str, Any]:
    """The model's JSON schema with $refs inlined: grammar-constrained decoders handle a
    flat schema most reliably."""
    schema = output.model_json_schema()
    defs = schema.pop("$defs", {})

    def resolve(node: Any) -> Any:
        if isinstance(node, dict):
            if "$ref" in node:
                return resolve(copy.deepcopy(defs[node["$ref"].split("/")[-1]]))
            return {k: resolve(v) for k, v in node.items()}
        if isinstance(node, list):
            return [resolve(v) for v in node]
        return node

    return resolve(schema)


class StructuredLLM:
    def __init__(self, backend: ChatBackend, config: ModelsConfig) -> None:
        self._backend = backend
        self._config = config

    def role(self, name: str) -> RoleConfig:
        return self._config.roles[name]

    async def call[T: BaseModel](
        self, role: str, messages: list[dict[str, str]], output: type[T], *,
        prompt_version: str | None = None,
    ) -> StructuredResult[T]:
        """Each attempt is traced as a generation, with the prompt version, under the current
        span (the graph node), and priced at the reference prices in models.yaml."""
        cfg = self.role(role)
        pricing = self._config.pricing
        schema = json_schema(output)
        calls: list[CallRecord] = []
        errors: list[str] = []

        models = [(cfg.model, "primary")]
        if cfg.fallback:
            models.append((cfg.fallback, "fallback"))
        for model, kind in models:
            convo = list(messages)
            for attempt_kind in (kind, f"{kind}_repair" if kind == "fallback" else "repair"):
                start_ns = time.time_ns()
                completion = await self._backend.complete(
                    model=model, messages=convo, schema=schema, temperature=cfg.temperature,
                    think=cfg.think, max_tokens=cfg.max_tokens)
                value, error = _parse(completion, output)
                compute_ms = completion.compute_ms if completion.compute_ms is not None \
                    else completion.duration_ms
                record = CallRecord(
                    model, attempt_kind, value is not None, error, completion.input_tokens,
                    completion.output_tokens, completion.duration_ms, compute_ms,
                    pricing.gpu_cost(compute_ms),
                    pricing.api_cost(model, completion.input_tokens, completion.output_tokens))
                calls.append(record)
                _trace_call(role, record, convo, completion, start_ns, cfg, prompt_version)
                if value is not None:
                    return StructuredResult(value=value, model=model, calls=calls)
                errors.append(f"{model}: {error}")
                # Repair: show the model its own output and exactly what was wrong with it.
                convo = [*messages,
                         {"role": "assistant", "content": completion.text[:4000]},
                         {"role": "user", "content":
                          "That output failed validation:\n" + error +
                          "\nReturn the corrected JSON object only."}]
        raise StructuredOutputFailed(role, errors, calls) from None


def _trace_call(role: str, record: CallRecord, messages: list[dict[str, str]],
                completion: Completion, start_ns: int, cfg: RoleConfig,
                prompt_version: str | None) -> None:
    usage = {k: v for k, v in (("input", record.input_tokens), ("output", record.output_tokens))
             if v is not None}
    if usage:
        usage["total"] = sum(usage.values())
    tracing.tracer().generation(
        f"{role}.{record.kind}", model=record.model, start_ns=start_ns,
        end_ns=start_ns + record.duration_ms * 1_000_000, input=messages, output=completion.text,
        usage=usage or None,
        # Langfuse's cost is the notional GPU cost; the hosted-API comparison is metadata.
        cost={"total": record.gpu_cost_usd},
        model_parameters={"temperature": cfg.temperature, "think": cfg.think,
                          "max_tokens": cfg.max_tokens},
        prompt_name=prompt_version.rsplit(".v", 1)[0] if prompt_version else None,
        prompt_version=prompt_version,
        level=None if record.ok else "WARNING", status_message=record.error,
        attempt_kind=record.kind, compute_ms=record.compute_ms,
        api_cost_usd=record.api_cost_usd, prompt=prompt_version)


def _parse[T: BaseModel](completion: Completion, output: type[T]) -> tuple[T | None, str | None]:
    text = completion.text.strip()
    try:
        return output.model_validate(json.loads(text)), None
    except json.JSONDecodeError as exc:
        return None, f"not valid JSON ({exc.msg} at position {exc.pos})"
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in e['loc']) or '(root)'}: {e['msg']}" for e in exc.errors()[:10])
        return None, problems
