"""Typed model calls: the Pydantic model is the output schema.

Failure ladder, from the design: one repair attempt that includes the validation error,
then the fallback model, then StructuredOutputFailed, which the graph routes to a person.
A model server that cannot be reached raises ModelUnavailable instead, so the job stays in
the queue and retries rather than escalating.
"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, ValidationError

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
        self, role: str, messages: list[dict[str, str]], output: type[T]
    ) -> StructuredResult[T]:
        cfg = self.role(role)
        schema = json_schema(output)
        calls: list[CallRecord] = []
        errors: list[str] = []

        models = [(cfg.model, "primary")]
        if cfg.fallback:
            models.append((cfg.fallback, "fallback"))
        for model, kind in models:
            convo = list(messages)
            for attempt_kind in (kind, f"{kind}_repair" if kind == "fallback" else "repair"):
                completion = await self._backend.complete(
                    model=model, messages=convo, schema=schema, temperature=cfg.temperature,
                    think=cfg.think, max_tokens=cfg.max_tokens)
                value, error = _parse(completion, output)
                calls.append(CallRecord(model, attempt_kind, value is not None, error,
                                        completion.input_tokens, completion.output_tokens,
                                        completion.duration_ms))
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
