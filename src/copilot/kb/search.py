"""Hybrid retrieval: vectors for fuzzy wording, full text for exact tokens, then a reranker.

pgvector top 30 and Postgres full-text top 30, filtered by product area and plan, merged with
reciprocal rank fusion; the cross-encoder picks the top 5. A second search always fetches the
policy document for the issue's category, so a refund question is never answered without the
refund policy.
"""

from __future__ import annotations

import re

from psycopg import AsyncConnection
from pydantic import BaseModel

from copilot.kb.ingest import vector_literal
from copilot.llm.backends import Embedder, Reranker

RRF_K = 60
_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")


class Evidence(BaseModel):
    chunk_id: str
    document_id: str
    document_version: str
    doc_type: str
    title_path: str
    content: str
    rrf_score: float = 0.0
    rerank_score: float = 0.0
    is_policy: bool = False


class Retrieval(BaseModel):
    query: str
    evidence: list[Evidence]
    top_score: float
    candidates: int


_COLUMNS = """
    c.id AS chunk_id, c.document_id, d.version AS document_version, d.doc_type,
    c.title_path, c.content
"""
# Area filter: the issue's area plus general articles; plan filter: articles for every plan
# or for the customer's plan. Reply macros are style guides, not evidence.
_FILTER = """
    d.doc_type <> 'macro'
    AND (%(area)s::text IS NULL OR d.product_area = %(area)s OR d.product_area = 'general')
    AND (cardinality(d.plans) = 0 OR %(plan)s::text IS NULL OR %(plan)s = ANY(d.plans))
"""


def _fts_query(text: str) -> str:
    """Any-word query: websearch syntax with OR, so hyphenated codes like AUTH-403 survive."""
    words = list(dict.fromkeys(w.lower() for w in _WORD.findall(text)))[:40]
    return " or ".join(words)


async def hybrid_search(
    conn: AsyncConnection,
    embedder: Embedder,
    reranker: Reranker,
    *,
    query: str,
    product_area: str | None,
    plan: str | None,
    policy_document: str | None,
    k_vector: int = 30,
    k_text: int = 30,
    top_n: int = 5,
    policy_chunks: int = 2,
) -> Retrieval:
    [query_vector] = await embedder.embed([query])
    params = {"area": product_area, "plan": plan, "vec": vector_literal(query_vector),
              "fts": _fts_query(query), "kv": k_vector, "kt": k_text}

    cur = await conn.execute(
        f"SELECT {_COLUMNS} FROM kb.chunks c JOIN kb.documents d ON d.id = c.document_id "
        f"WHERE {_FILTER} ORDER BY c.embedding <=> %(vec)s::vector LIMIT %(kv)s", params)
    by_vector = await cur.fetchall()
    by_text = []
    if params["fts"]:
        cur = await conn.execute(
            f"""
            WITH q AS (SELECT websearch_to_tsquery('simple', %(fts)s)
                              || websearch_to_tsquery('english', %(fts)s) AS q)
            SELECT {_COLUMNS} FROM kb.chunks c JOIN kb.documents d ON d.id = c.document_id, q
             WHERE {_FILTER} AND c.tsv @@ q.q
             ORDER BY ts_rank_cd(c.tsv, q.q) DESC LIMIT %(kt)s
            """, params)
        by_text = await cur.fetchall()

    fused: dict[str, Evidence] = {}
    for ranking in (by_vector, by_text):
        for rank, row in enumerate(ranking, start=1):
            ev = fused.setdefault(row["chunk_id"], Evidence(**row))
            ev.rrf_score += 1.0 / (RRF_K + rank)
    candidates = sorted(fused.values(), key=lambda e: e.rrf_score, reverse=True)[:20]
    scores = await reranker.rerank(query, [f"{e.title_path}\n{e.content}" for e in candidates])
    for ev, score in zip(candidates, scores, strict=True):
        ev.rerank_score = score
    top = sorted(candidates, key=lambda e: e.rerank_score, reverse=True)[:top_n]

    if policy_document:
        cur = await conn.execute(
            f"SELECT {_COLUMNS} FROM kb.chunks c JOIN kb.documents d ON d.id = c.document_id "
            "WHERE c.document_id = %s ORDER BY c.position", [policy_document])
        policy = [Evidence(**r, is_policy=True) for r in await cur.fetchall()]
        if policy:
            p_scores = await reranker.rerank(query, [f"{e.title_path}\n{e.content}" for e in policy])
            for ev, score in zip(policy, p_scores, strict=True):
                ev.rerank_score = score
            chosen = {e.chunk_id for e in top}
            for ev in sorted(policy, key=lambda e: e.rerank_score, reverse=True)[:policy_chunks]:
                if ev.chunk_id in chosen:
                    next(e for e in top if e.chunk_id == ev.chunk_id).is_policy = True
                else:
                    top.append(ev)

    return Retrieval(query=query, evidence=top, candidates=len(fused),
                     top_score=max((e.rerank_score for e in top if not e.is_policy), default=0.0))
