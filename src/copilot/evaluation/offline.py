"""Offline stand-ins for the embedding and reranking servers, for tests and for the
evaluation harness's offline mode: no model server needed, and every run is the same.

HashEmbedder: bag-of-words hashed into 1024 dimensions, so texts sharing words are close.
OverlapReranker: the share of query words found in the text, in [0, 1].
"""

from __future__ import annotations

import hashlib
import math
import re

_WORD = re.compile(r"[a-z0-9]+")
_STOP = {"the", "a", "an", "and", "or", "to", "of", "for", "my", "i", "we", "our", "is", "was",
         "it", "in", "on", "me", "please", "this", "that", "with", "be", "are", "you", "can"}
DIM = 1024


def words(text: str) -> list[str]:
    return [w for w in _WORD.findall(text.lower()) if w not in _STOP]


class HashEmbedder:
    def __init__(self) -> None:
        self.calls = 0

    async def embed(self, texts: list[str]) -> list[list[float]]:
        self.calls += 1
        out = []
        for text in texts:
            v = [0.0] * DIM
            for w in words(text):
                v[int(hashlib.md5(w.encode()).hexdigest(), 16) % DIM] += 1.0
            norm = math.sqrt(sum(x * x for x in v)) or 1.0
            out.append([x / norm for x in v])
        return out


class OverlapReranker:
    async def rerank(self, query: str, texts: list[str]) -> list[float]:
        q = set(words(query))
        return [len(q & set(words(t))) / len(q) if q else 0.0 for t in texts]
