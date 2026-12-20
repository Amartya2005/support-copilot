"""models.yaml and routing.yaml, loaded and validated."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field


class RoleConfig(BaseModel):
    model: str
    fallback: str | None = None
    temperature: float = 0.0
    think: bool = False
    max_tokens: int = 2048


class TokenPrice(BaseModel):
    input: float = 0.0    # USD per million tokens
    output: float = 0.0


class Pricing(BaseModel):
    """Reference prices for the notional cost of a model call (see models.yaml)."""
    gpu_hour_usd: float = 0.0
    tokens: dict[str, TokenPrice] = Field(default_factory=dict)

    def gpu_cost(self, compute_ms: int | None) -> float:
        return round((compute_ms or 0) / 3_600_000 * self.gpu_hour_usd, 8)

    def api_cost(self, model: str, input_tokens: int | None, output_tokens: int | None) -> float:
        price = self.tokens.get(model)
        if price is None:
            return 0.0
        return round(((input_tokens or 0) * price.input + (output_tokens or 0) * price.output) / 1e6, 8)


class ModelsConfig(BaseModel):
    backend: Literal["ollama", "openai"] = "ollama"
    roles: dict[str, RoleConfig]
    embeddings: dict = Field(default_factory=dict)
    reranker: dict = Field(default_factory=dict)
    pricing: Pricing = Pricing()

    @classmethod
    def from_file(cls, path: Path) -> ModelsConfig:
        return cls.model_validate(yaml.safe_load(Path(path).read_text()))


class CategoryRule(BaseModel):
    policy_document: str | None = None
    requires_systems: list[str] = Field(default_factory=list)
    requires_customer: bool = False
    escalate_to: str | None = None


class ConfidenceConfig(BaseModel):
    knn_k: int = 7
    knn_min_share: float = 0.5
    min_evidence_score: float = 0.35


class GroundingConfig(BaseModel):
    max_attempts: int = 2


class AutoResolutionConfig(BaseModel):
    # Run actions policy allows and send the reply with no person involved.
    enabled: bool = True
    # Also send replies that propose no action (pure questions). Off until the grounding and
    # routing thresholds are tuned on the evaluation set: such drafts wait for review.
    informational_replies: bool = False


class RoutingConfig(BaseModel):
    confidence: ConfidenceConfig = ConfidenceConfig()
    grounding: GroundingConfig = GroundingConfig()
    auto_resolution: AutoResolutionConfig = AutoResolutionConfig()
    categories: dict[str, CategoryRule]

    @classmethod
    def from_file(cls, path: Path) -> RoutingConfig:
        return cls.model_validate(yaml.safe_load(Path(path).read_text()))
