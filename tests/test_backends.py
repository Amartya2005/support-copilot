"""The model-server clients speak the right wire format (checked against mock servers)."""

from __future__ import annotations

import json

import httpx
import pytest

from copilot.llm.backends import (
    LlamaCppReranker,
    ModelUnavailable,
    OllamaChat,
    OllamaEmbedder,
    OpenAICompatibleChat,
    OpenAICompatibleEmbedder,
    TeiReranker,
)

SCHEMA = {"type": "object", "properties": {"x": {"type": "integer"}}}


def server(handler):
    seen: list[httpx.Request] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    return httpx.AsyncClient(transport=httpx.MockTransport(wrapped)), seen


async def test_ollama_chat_sends_schema_and_think_switch():
    client, seen = server(lambda r: httpx.Response(200, json={
        "message": {"content": '{"x": 1}', "thinking": "hmm"}, "prompt_eval_count": 12, "eval_count": 3}))
    c = await OllamaChat(client, "http://ollama:11434/").complete(
        model="qwen3.5:4b", messages=[{"role": "user", "content": "hi"}], schema=SCHEMA,
        temperature=0, think=False, max_tokens=50)
    body = json.loads(seen[0].content)
    assert seen[0].url == "http://ollama:11434/api/chat"
    assert body["format"] == SCHEMA and body["think"] is False and body["stream"] is False
    assert body["options"] == {"temperature": 0, "num_predict": 50}
    assert (c.text, c.input_tokens, c.output_tokens) == ('{"x": 1}', 12, 3)


async def test_openai_compatible_chat_for_vllm():
    client, seen = server(lambda r: httpx.Response(200, json={
        "choices": [{"message": {"content": '{"x": 2}'}}],
        "usage": {"prompt_tokens": 7, "completion_tokens": 2}}))
    c = await OpenAICompatibleChat(client, "http://vllm:8000/v1", api_key="k").complete(
        model="m", messages=[], schema=SCHEMA, temperature=0, think=True, max_tokens=10)
    body = json.loads(seen[0].content)
    assert body["response_format"]["json_schema"]["schema"] == SCHEMA
    assert body["chat_template_kwargs"] == {"enable_thinking": True}
    assert seen[0].headers["authorization"] == "Bearer k"
    assert c.text == '{"x": 2}' and c.output_tokens == 2


async def test_embedders():
    client, _ = server(lambda r: httpx.Response(200, json={"embeddings": [[0.1], [0.2]]}))
    assert await OllamaEmbedder(client, "http://o", "bge-m3").embed(["a", "b"]) == [[0.1], [0.2]]
    client, _ = server(lambda r: httpx.Response(200, json={"data": [
        {"index": 1, "embedding": [2.0]}, {"index": 0, "embedding": [1.0]}]}))
    assert await OpenAICompatibleEmbedder(client, "http://v", "bge-m3").embed(["a", "b"]) == [[1.0], [2.0]]


async def test_tei_reranker_returns_scores_in_input_order():
    client, seen = server(lambda r: httpx.Response(200, json=[
        {"index": 2, "score": 0.9}, {"index": 0, "score": 0.1}, {"index": 1, "score": 0.5}]))
    assert await TeiReranker(client, "http://tei").rerank("q", ["a", "b", "c"]) == [0.1, 0.5, 0.9]
    assert json.loads(seen[0].content)["texts"] == ["a", "b", "c"]
    assert await TeiReranker(client, "http://tei").rerank("q", []) == []


async def test_llama_cpp_reranker_maps_logits_like_tei():
    client, seen = server(lambda r: httpx.Response(200, json={"model": "bge", "results": [
        {"index": 1, "relevance_score": 0.0}, {"index": 0, "relevance_score": 2.0},
        {"index": 2, "relevance_score": -3.0}]}))
    scores = await LlamaCppReranker(client, "http://llama/").rerank("q", ["a", "b", "c"])
    assert [round(x, 4) for x in scores] == [0.8808, 0.5, 0.0474]
    sent = json.loads(seen[0].content)
    assert seen[0].url.path == "/v1/rerank" and sent["documents"] == ["a", "b", "c"] and sent["top_n"] == 3
    raw = await LlamaCppReranker(client, "http://llama", logits=False).rerank("q", ["a", "b", "c"])
    assert raw == [2.0, 0.0, -3.0]
    assert await LlamaCppReranker(client, "http://llama").rerank("q", []) == []


@pytest.mark.parametrize("response", [httpx.Response(503), httpx.Response(404, text="model not found")])
async def test_server_down_or_model_missing_is_unavailable(response):
    client, _ = server(lambda r: response)
    with pytest.raises(ModelUnavailable):
        await OllamaChat(client, "http://o").complete(model="m", messages=[], schema=SCHEMA,
                                                      temperature=0, think=False, max_tokens=1)


async def test_connection_refused_is_unavailable():
    def refuse(request):
        raise httpx.ConnectError("refused")

    client, _ = server(refuse)
    with pytest.raises(ModelUnavailable):
        await OllamaEmbedder(client, "http://o", "bge-m3").embed(["a"])
