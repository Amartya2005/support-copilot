"""Everything the case graph needs from the outside world, built once per worker process."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from string import Template

import httpx
from psycopg_pool import AsyncConnectionPool

from copilot.actions.executor import Executor
from copilot.adapters import Adapters, build_adapters
from copilot.config import Settings
from copilot.db import open_pool
from copilot.intake.sla import SlaPolicy
from copilot.llm.backends import (
    ChatBackend,
    Embedder,
    LlamaCppReranker,
    OllamaChat,
    OllamaEmbedder,
    OpenAICompatibleChat,
    OpenAICompatibleEmbedder,
    Reranker,
    TeiReranker,
)
from copilot.llm.config import ModelsConfig, RoutingConfig
from copilot.llm.structured import StructuredLLM
from copilot.policy.client import PolicyClient, policy_version

PROMPT_VERSIONS = {"triage": "triage.v1", "resolution": "resolution.v4", "escalation": "brief.v1"}


@dataclass
class Prompt:
    version: str
    template: Template

    def render(self, **values: str) -> str:
        return self.template.safe_substitute(**values)


def load_prompts(prompts_dir: Path) -> dict[str, Prompt]:
    return {role: Prompt(version, Template((Path(prompts_dir) / f"{version}.md").read_text()))
            for role, version in PROMPT_VERSIONS.items()}


@dataclass
class Deps:
    settings: Settings
    pool: AsyncConnectionPool
    adapters: Adapters
    llm: StructuredLLM
    embedder: Embedder
    reranker: Reranker
    routing: RoutingConfig
    sla: SlaPolicy
    prompts: dict[str, Prompt]
    policy: PolicyClient
    http: httpx.AsyncClient | None = None

    @property
    def executor(self) -> Executor:
        return Executor(self.pool, self.adapters)

    async def aclose(self) -> None:
        await self.adapters.aclose()
        if self.http is not None:
            await self.http.aclose()
        await self.pool.close()


def model_clients(settings: Settings, models: ModelsConfig,
                  http: httpx.AsyncClient) -> tuple[ChatBackend, Embedder, Reranker]:
    embed_url = settings.embeddings_base_url or settings.llm_base_url
    embed_model = models.embeddings.get("model", "bge-m3")
    if models.backend == "ollama":
        chat: ChatBackend = OllamaChat(http, settings.llm_base_url)
        embedder: Embedder = OllamaEmbedder(http, embed_url, embed_model)
    else:
        chat = OpenAICompatibleChat(http, settings.llm_base_url)
        embedder = OpenAICompatibleEmbedder(http, embed_url, embed_model)
    reranker: Reranker = (
        LlamaCppReranker(http, settings.reranker_url, logits=not settings.reranker_raw_scores)
        if settings.reranker_backend == "llama_cpp" else TeiReranker(http, settings.reranker_url))
    return chat, embedder, reranker


async def build_deps(settings: Settings) -> Deps:
    models = ModelsConfig.from_file(settings.models_config_path)
    http = httpx.AsyncClient()
    chat, embedder, reranker = model_clients(settings, models, http)
    return Deps(
        settings=settings,
        pool=await open_pool(settings.database_url),
        adapters=build_adapters(settings),
        llm=StructuredLLM(chat, models),
        embedder=embedder,
        reranker=reranker,
        routing=RoutingConfig.from_file(settings.routing_config_path),
        sla=SlaPolicy.from_file(settings.sla_config_path),
        prompts=load_prompts(settings.prompts_dir),
        policy=PolicyClient(http, settings.opa_url, version=policy_version(settings.policy_dir)),
        http=http,
    )
