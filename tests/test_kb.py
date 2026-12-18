"""Knowledge ingestion and chunking."""

from __future__ import annotations

import psycopg
import pytest
from psycopg.rows import dict_row

from copilot.kb.ingest import chunk_markdown, ingest_knowledge, parse_document
from tests.fakes import HashEmbedder

DOC = b"""---
title: Exports
doc_type: article
product_area: exports
plans: [business, enterprise]
---

# Exports

Intro text.

## CSV

How CSV works.

### Limits

Up to 1 GB.

## Scheduled
""" + b"\n\n".join(b"Paragraph %d " % i + b"word " * 120 for i in range(8))


def test_chunks_follow_headings_with_title_paths():
    doc = parse_document("product/exports", DOC)
    paths = [c.title_path for c in doc.chunks]
    assert paths[:3] == ["Exports", "Exports > CSV", "Exports > CSV > Limits"]
    assert doc.plans == ["business", "enterprise"] and len(doc.version) == 40


def test_long_section_is_split_at_paragraphs():
    scheduled = [c for c in parse_document("x", DOC).chunks if c.title_path == "Exports > Scheduled"]
    assert len(scheduled) > 1
    assert all(c.content.startswith("Paragraph") for c in scheduled)


def test_front_matter_is_required():
    with pytest.raises(ValueError, match="front matter"):
        parse_document("x", b"# no front matter")
    assert chunk_markdown("T", "") == []


async def test_reingest_skips_unchanged_files(settings, tmp_path, kb):
    (tmp_path / "a.md").write_bytes(DOC)
    embedder = HashEmbedder()
    # Run against the real schema in a transaction that is rolled back.
    async with await psycopg.AsyncConnection.connect(settings.database_url, row_factory=dict_row) as conn:
        first = await ingest_knowledge(conn, embedder, tmp_path)
        second = await ingest_knowledge(conn, embedder, tmp_path)
        forced = await ingest_knowledge(conn, embedder, tmp_path, force=True)
        await conn.rollback()
    assert first["indexed"] == 1 and first["removed"] > 0   # the shared docs are not in tmp_path
    assert second == {"indexed": 0, "unchanged": 1, "removed": 0, "chunks": 0}
    assert forced["indexed"] == 1
