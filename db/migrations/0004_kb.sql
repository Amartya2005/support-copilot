-- Knowledge base: retrieval data, rebuilt from the Markdown files in git at any time.

CREATE SCHEMA IF NOT EXISTS kb;

CREATE TABLE kb.documents (
    id              text PRIMARY KEY,              -- path in the knowledge repo, e.g. billing/refunds.md
    title           text NOT NULL,
    doc_type        text NOT NULL CHECK (doc_type IN ('article', 'runbook', 'policy', 'macro')),
    product_area    text NOT NULL,
    plans           text[] NOT NULL DEFAULT '{}',  -- empty means all plans
    version         text NOT NULL,                 -- git blob sha of the file
    effective_date  date,
    content_hash    text NOT NULL,
    indexed_at      timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE kb.chunks (
    id            text PRIMARY KEY,                -- "<document id>#<position>", cited as [doc:chunk]
    document_id   text NOT NULL REFERENCES kb.documents (id) ON DELETE CASCADE,
    position      integer NOT NULL,
    title_path    text NOT NULL,                   -- "Billing > Refunds > Duplicate charges"
    content       text NOT NULL,
    token_count   integer NOT NULL,
    embedding     vector(1024),                    -- BGE-M3
    tsv           tsvector GENERATED ALWAYS AS (
                      setweight(to_tsvector('simple', coalesce(title_path, '')), 'A') ||
                      setweight(to_tsvector('english', coalesce(content, '')), 'B') ||
                      setweight(to_tsvector('simple', coalesce(content, '')), 'C')
                  ) STORED,
    UNIQUE (document_id, position)
);
CREATE INDEX chunks_embedding_idx ON kb.chunks USING hnsw (embedding vector_cosine_ops);
CREATE INDEX chunks_tsv_idx ON kb.chunks USING gin (tsv);
