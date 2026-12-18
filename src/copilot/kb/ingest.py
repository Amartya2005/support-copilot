"""Index the Markdown knowledge base and the labelled triage examples into Postgres.

Chunks follow headings (a procedure stays in one piece) and carry their title path, which is
also embedded, so a lone paragraph keeps its context. Only files whose content changed are
re-indexed; files that were deleted are removed.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import yaml
from psycopg import AsyncConnection

from copilot.llm.backends import Embedder

log = logging.getLogger(__name__)

MAX_TOKENS = 500
TARGET_TOKENS = 400
DOC_TYPES = {"article", "runbook", "policy", "macro"}
_HEADING = re.compile(r"^(#{1,6})\s+(.*\S)\s*$")


def estimate_tokens(text: str) -> int:
    return int(len(text.split()) * 1.3) + 1


def vector_literal(values: list[float]) -> str:
    return "[" + ",".join(f"{v:.6f}" for v in values) + "]"


def git_blob_sha(data: bytes) -> str:
    """The id git gives this content, so a reply can be traced to an exact file version."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


@dataclass
class Chunk:
    position: int
    title_path: str
    content: str

    @property
    def embed_text(self) -> str:
        return f"{self.title_path}\n\n{self.content}"


@dataclass
class Document:
    id: str
    title: str
    doc_type: str
    product_area: str
    plans: list[str]
    effective_date: date | None
    version: str
    content_hash: str
    chunks: list[Chunk]


def parse_document(doc_id: str, raw: bytes) -> Document:
    text = raw.decode("utf-8")
    if not text.startswith("---\n"):
        raise ValueError(f"{doc_id}: missing front matter")
    _, front, body = text.split("---\n", 2)
    meta = yaml.safe_load(front) or {}
    for key in ("title", "doc_type", "product_area"):
        if not meta.get(key):
            raise ValueError(f"{doc_id}: front matter needs {key!r}")
    if meta["doc_type"] not in DOC_TYPES:
        raise ValueError(f"{doc_id}: doc_type must be one of {sorted(DOC_TYPES)}")
    return Document(
        id=doc_id,
        title=meta["title"],
        doc_type=meta["doc_type"],
        product_area=meta["product_area"],
        plans=list(meta.get("plans") or []),
        effective_date=meta.get("effective_date"),
        version=git_blob_sha(raw),
        content_hash=hashlib.sha256(raw).hexdigest(),
        chunks=chunk_markdown(meta["title"], body),
    )


def chunk_markdown(title: str, body: str) -> list[Chunk]:
    """Split on headings; split a section longer than MAX_TOKENS at paragraph breaks."""
    sections: list[tuple[list[str], list[str]]] = []
    path: list[str] = []
    lines: list[str] = []

    def flush() -> None:
        content = "\n".join(lines).strip()
        if content:
            sections.append(([title, *path], [content]))
        lines.clear()

    for line in body.splitlines():
        m = _HEADING.match(line)
        if m:
            flush()
            level, heading = len(m.group(1)), m.group(2)
            if level == 1:
                path = []
            else:
                path = path[: level - 2] + [heading]
            continue
        lines.append(line)
    flush()

    chunks: list[Chunk] = []
    for section_path, (content,) in sections:
        title_path = " > ".join(dict.fromkeys(section_path))  # drop a repeated title
        for piece in _split(content):
            chunks.append(Chunk(len(chunks) + 1, title_path, piece))
    return chunks


def _split(content: str) -> list[str]:
    if estimate_tokens(content) <= MAX_TOKENS:
        return [content]
    pieces, current = [], []
    for para in re.split(r"\n\s*\n", content):
        if current and estimate_tokens("\n\n".join([*current, para])) > TARGET_TOKENS:
            pieces.append("\n\n".join(current))
            current = []
        current.append(para)
    if current:
        pieces.append("\n\n".join(current))
    return pieces


async def ingest_knowledge(conn: AsyncConnection, embedder: Embedder, root: Path, *,
                           force: bool = False) -> dict:
    """Bring kb.documents/kb.chunks in line with the files under `root`. Unchanged files are
    skipped unless `force` (needed after switching the embedding model)."""
    root = Path(root)
    files = {p.relative_to(root).with_suffix("").as_posix(): p
             for p in sorted(root.rglob("*.md")) if p.name.lower() != "readme.md"}
    cur = await conn.execute("SELECT id, content_hash FROM kb.documents")
    indexed = {r["id"]: r["content_hash"] for r in await cur.fetchall()}

    stats = {"indexed": 0, "unchanged": 0, "removed": 0, "chunks": 0}
    for doc_id, path in files.items():
        raw = path.read_bytes()
        if not force and indexed.get(doc_id) == hashlib.sha256(raw).hexdigest():
            stats["unchanged"] += 1
            continue
        doc = parse_document(doc_id, raw)
        vectors = await embedder.embed([c.embed_text for c in doc.chunks])
        async with conn.transaction():
            await conn.execute("DELETE FROM kb.documents WHERE id = %s", [doc.id])
            await conn.execute(
                "INSERT INTO kb.documents (id, title, doc_type, product_area, plans, version, "
                "effective_date, content_hash) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                [doc.id, doc.title, doc.doc_type, doc.product_area, doc.plans, doc.version,
                 doc.effective_date, doc.content_hash])
            for chunk, vector in zip(doc.chunks, vectors, strict=True):
                await conn.execute(
                    "INSERT INTO kb.chunks (id, document_id, position, title_path, content, "
                    "token_count, embedding) VALUES (%s, %s, %s, %s, %s, %s, %s::vector)",
                    [f"{doc.id}:{chunk.position}", doc.id, chunk.position, chunk.title_path,
                     chunk.content, estimate_tokens(chunk.content), vector_literal(vector)])
        stats["indexed"] += 1
        stats["chunks"] += len(doc.chunks)
        log.info("indexed %s (%d chunks, version %s)", doc.id, len(doc.chunks), doc.version[:8])

    gone = sorted(set(indexed) - set(files))
    if gone:
        await conn.execute("DELETE FROM kb.documents WHERE id = ANY(%s)", [gone])
        stats["removed"] = len(gone)
    return stats


async def ingest_triage_examples(conn: AsyncConnection, embedder: Embedder, path: Path) -> dict:
    text = await asyncio.to_thread(Path(path).read_text)
    examples = [json.loads(line) for line in text.splitlines() if line.strip()]
    cur = await conn.execute("SELECT id, text_hash FROM kb.triage_examples")
    indexed = {r["id"]: r["text_hash"] for r in await cur.fetchall()}

    def text_hash(e: dict) -> str:
        return hashlib.sha256(f"{e['category']}|{e['product_area']}|{e['text']}".encode()).hexdigest()

    changed = [e for e in examples if indexed.get(e["id"]) != text_hash(e)]
    vectors = await embedder.embed([e["text"] for e in changed]) if changed else []
    async with conn.transaction():
        for e, vector in zip(changed, vectors, strict=True):
            await conn.execute(
                "INSERT INTO kb.triage_examples (id, text, category, product_area, text_hash, embedding) "
                "VALUES (%s, %s, %s, %s, %s, %s::vector) ON CONFLICT (id) DO UPDATE SET "
                "text = EXCLUDED.text, category = EXCLUDED.category, "
                "product_area = EXCLUDED.product_area, text_hash = EXCLUDED.text_hash, "
                "embedding = EXCLUDED.embedding",
                [e["id"], e["text"], e["category"], e["product_area"], text_hash(e),
                 vector_literal(vector)])
        gone = sorted(set(indexed) - {e["id"] for e in examples})
        if gone:
            await conn.execute("DELETE FROM kb.triage_examples WHERE id = ANY(%s)", [gone])
    return {"examples": len(examples), "embedded": len(changed), "removed": len(gone)}
