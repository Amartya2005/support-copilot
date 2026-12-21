"""Model servers: chat with a JSON schema, embeddings, reranking.

Two chat backends behind one interface: Ollama's native API (development) and any
OpenAI-compatible server (vLLM on a GPU box). Both constrain output to a JSON schema, so the
server can only produce valid JSON for it.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import Any, Protocol

import httpx


class ModelUnavailable(Exception):
    """The model server could not be reached. The job stays queued and retries later."""


@dataclass
class Completion:
    text: str
    input_tokens: int | None
    output_tokens: int | None
    duration_ms: int
    # Time the model server spent computing (prompt + generation), when it reports it; the
    # notional GPU cost is priced on this. Wall time otherwise.
    compute_ms: int | None = None


class ChatBackend(Protocol):
    async def complete(
        self,
        *,
        model: str,
        messages: list[dict[str, str]],
        schema: dict[str, Any],
        temperature: float,
        think: bool,
        max_tokens: int,
    ) -> Completion: ...


class Embedder(Protocol):
    async def embed(self, texts: list[str]) -> list[list[float]]: ...


class Reranker(Protocol):
    async def rerank(self, query: str, texts: list[str]) -> list[float]:
        """A relevance score in [0, 1] for each text, in input order."""
        ...


async def _post(client: httpx.AsyncClient, url: str, payload: dict, timeout_s: float,
                headers: dict[str, str] | None = None) -> dict:
    try:
        response = await client.post(url, json=payload, timeout=timeout_s, headers=headers)
    except httpx.TransportError as exc:  # includes timeouts
        raise ModelUnavailable(f"{url}: {exc.__class__.__name__}") from exc
    if response.status_code >= 500 or response.status_code == 404:
        raise ModelUnavailable(f"{url}: HTTP {response.status_code} {response.text[:200]}")
    response.raise_for_status()
    return response.json()


def _ns_to_ms(*durations: int | None) -> int | None:
    known = [d for d in durations if isinstance(d, int)]
    return sum(known) // 1_000_000 if known else None


class OllamaChat:
    def __init__(self, client: httpx.AsyncClient, base_url: str, timeout: float = 600.0) -> None:
        self._client, self._url, self._timeout = client, base_url.rstrip("/"), timeout

    async def complete(self, *, model, messages, schema, temperature, think, max_tokens) -> Completion:
        start = time.monotonic()
        data = await _post(self._client, f"{self._url}/api/chat", {
            "model": model,
            "messages": messages,
            "stream": False,
            "format": schema,
            "think": think,
            "options": {"temperature": temperature, "num_predict": max_tokens},
        }, self._timeout)
        return Completion(
            text=data["message"]["content"],
            input_tokens=data.get("prompt_eval_count"),
            output_tokens=data.get("eval_count"),
            duration_ms=int((time.monotonic() - start) * 1000),
            compute_ms=_ns_to_ms(data.get("prompt_eval_duration"), data.get("eval_duration")),
        )


class OpenAICompatibleChat:
    def __init__(self, client: httpx.AsyncClient, base_url: str, timeout: float = 600.0,
                 api_key: str | None = None) -> None:
        self._client, self._url, self._timeout = client, base_url.rstrip("/"), timeout
        self._headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}

    async def complete(self, *, model, messages, schema, temperature, think, max_tokens) -> Completion:
        start = time.monotonic()
        data = await _post(self._client, f"{self._url}/chat/completions", {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "response_format": {"type": "json_schema",
                                "json_schema": {"name": "output", "schema": schema, "strict": False}},
            # vLLM passes this to the chat template (Qwen thinking switch).
            "chat_template_kwargs": {"enable_thinking": think},
        }, self._timeout, self._headers)
        usage = data.get("usage") or {}
        return Completion(
            text=data["choices"][0]["message"]["content"],
            input_tokens=usage.get("prompt_tokens"),
            output_tokens=usage.get("completion_tokens"),
            duration_ms=int((time.monotonic() - start) * 1000),
        )


class OllamaEmbedder:
    def __init__(self, client: httpx.AsyncClient, base_url: str, model: str,
                 timeout: float = 120.0) -> None:
        self._client, self._url, self._model, self._timeout = client, base_url.rstrip("/"), model, timeout

    async def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        data = await _post(self._client, f"{self._url}/api/embed",
                           {"model": self._model, "input": texts}, self._timeout)
        return data["embeddings"]


class OpenAICompatibleEmbedder:
    def __init__(self, client: httpx.AsyncClient, base_url: str, model: str,
                 timeout: float = 120.0) -> None:
        self._client, self._url, self._model, self._timeout = client, base_url.rstrip("/"), model, timeout

    async def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        data = await _post(self._client, f"{self._url}/embeddings",
                           {"model": self._model, "input": texts}, self._timeout)
        return [item["embedding"] for item in sorted(data["data"], key=lambda d: d["index"])]


class TeiReranker:
    """Cross-encoder served by text-embeddings-inference (POST /rerank)."""

    def __init__(self, client: httpx.AsyncClient, base_url: str, timeout: float = 60.0) -> None:
        self._client, self._url, self._timeout = client, base_url.rstrip("/"), timeout

    async def rerank(self, query: str, texts: list[str]) -> list[float]:
        if not texts:
            return []
        try:
            response = await self._client.post(
                f"{self._url}/rerank", json={"query": query, "texts": texts, "truncate": True},
                timeout=self._timeout)
        except httpx.TransportError as exc:
            raise ModelUnavailable(f"reranker: {exc.__class__.__name__}") from exc
        if response.status_code >= 400:
            raise ModelUnavailable(f"reranker: HTTP {response.status_code}")
        scores = [0.0] * len(texts)
        for item in response.json():
            scores[item["index"]] = float(item["score"])
        return scores


class LlamaCppReranker:
    """The same cross-encoder (a GGUF build of bge-reranker-v2-m3) served by llama.cpp's
    server with --reranking (POST /v1/rerank). For machines text-embeddings-inference has no
    image for, such as ARM servers.

    llama.cpp returns the model's raw logit; text-embeddings-inference returns its sigmoid,
    which is what the routing thresholds were tuned on, so `logits=True` maps them the same way.
    """

    def __init__(self, client: httpx.AsyncClient, base_url: str, timeout: float = 120.0,
                 logits: bool = True) -> None:
        self._client, self._url, self._timeout, self._logits = client, base_url.rstrip("/"), timeout, logits

    async def rerank(self, query: str, texts: list[str]) -> list[float]:
        if not texts:
            return []
        try:
            response = await self._client.post(
                f"{self._url}/v1/rerank", json={"query": query, "documents": texts, "top_n": len(texts)},
                timeout=self._timeout)
        except httpx.TransportError as exc:
            raise ModelUnavailable(f"reranker: {exc.__class__.__name__}") from exc
        if response.status_code >= 400:
            raise ModelUnavailable(f"reranker: HTTP {response.status_code}")
        scores = [0.0] * len(texts)
        for item in response.json()["results"]:
            raw = float(item["relevance_score"])
            scores[item["index"]] = 1 / (1 + math.exp(-raw)) if self._logits else raw
        return scores
