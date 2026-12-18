-- Milestone 2: the case graph runs, its drafts, and what each model call cost.

-- One row per run of the case graph over a ticket. A run's LangGraph thread is
-- 'ticket:<id>:run:<n>', so a crashed run resumes from its last checkpoint and any
-- ticket can be re-run later against a new prompt or model.
CREATE TABLE support.case_runs (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    ticket_id    bigint NOT NULL REFERENCES support.tickets (id),
    run_no       integer NOT NULL,
    thread_id    text NOT NULL UNIQUE,
    graph_version text NOT NULL,
    status       text NOT NULL DEFAULT 'started' CHECK (status IN ('started', 'completed', 'failed')),
    outcome      text,
    error        text,
    started_at   timestamptz NOT NULL DEFAULT now(),
    finished_at  timestamptz,
    UNIQUE (ticket_id, run_no)
);
CREATE UNIQUE INDEX case_runs_one_open_run ON support.case_runs (ticket_id) WHERE status = 'started';

-- Issues belong to a run: a later run (new customer message) re-triages from scratch.
ALTER TABLE support.issues ADD COLUMN run_id bigint REFERENCES support.case_runs (id);
ALTER TABLE support.issues DROP CONSTRAINT issues_ticket_id_position_key;
CREATE UNIQUE INDEX issues_run_position_key ON support.issues (run_id, position);

-- The evidence each issue was answered from, with the document version, so it is always
-- possible to tell which version of an article a reply relied on.
CREATE TABLE support.issue_evidence (
    issue_id          bigint NOT NULL REFERENCES support.issues (id),
    chunk_id          text NOT NULL,
    document_version  text NOT NULL,
    rank              smallint NOT NULL,
    rerank_score      real,
    is_policy         boolean NOT NULL DEFAULT false,
    PRIMARY KEY (issue_id, chunk_id)
);

-- A reply the resolution model drafted and the grounding check passed. Milestone 2 never
-- sends it: a person reviews it. Citation markers are kept; they are stripped on sending.
CREATE TABLE support.drafts (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    ticket_id       bigint NOT NULL REFERENCES support.tickets (id),
    issue_id        bigint REFERENCES support.issues (id),
    run_id          bigint NOT NULL REFERENCES support.case_runs (id),
    body            text NOT NULL,
    internal_note   text,
    citations       text[] NOT NULL,
    grounding       jsonb NOT NULL,
    model           text NOT NULL,
    prompt_version  text NOT NULL,
    status          text NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'sent', 'discarded')),
    created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX drafts_ticket_idx ON support.drafts (ticket_id, created_at DESC);

-- Every model call: tokens and time, for the notional cost per ticket and to compare models.
CREATE TABLE support.model_calls (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    ticket_id       bigint REFERENCES support.tickets (id),
    run_id          bigint REFERENCES support.case_runs (id),
    node            text NOT NULL,
    model           text NOT NULL,
    prompt_version  text NOT NULL,
    attempt         smallint NOT NULL,
    kind            text NOT NULL CHECK (kind IN ('primary', 'repair', 'fallback', 'fallback_repair')),
    ok              boolean NOT NULL,
    error           text,
    input_tokens    integer,
    output_tokens   integer,
    duration_ms     integer,
    created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX model_calls_ticket_idx ON support.model_calls (ticket_id);

ALTER TABLE support.tickets ADD COLUMN escalation_reason text;
ALTER TABLE support.tickets DROP CONSTRAINT tickets_status_check;
ALTER TABLE support.tickets ADD CONSTRAINT tickets_status_check CHECK (status IN (
    'received', 'processing', 'draft_ready', 'awaiting_approval', 'awaiting_customer',
    'escalated', 'resolved', 'closed'));

ALTER TABLE audit.events DROP CONSTRAINT events_event_type_check;
ALTER TABLE audit.events ADD CONSTRAINT events_event_type_check CHECK (event_type IN (
    'received', 'message_received', 'classified', 'context_fetched', 'retrieved', 'drafted',
    'proposed', 'grounding_checked', 'policy_decided', 'approval_requested', 'approved',
    'rejected', 'edited', 'executed', 'retried', 'fallback_used', 'escalated', 'replied',
    'follow_up_scheduled', 'reopened', 'closed', 'integrity_checked'));

-- Labelled example tickets for the nearest-neighbour check on triage. If the model's
-- category disagrees with the examples closest to the ticket, confidence is low.
CREATE TABLE kb.triage_examples (
    id            text PRIMARY KEY,
    text          text NOT NULL,
    category      text NOT NULL,
    product_area  text NOT NULL,
    text_hash     text NOT NULL,
    embedding     vector(1024) NOT NULL
);

ALTER TABLE support.issues DROP CONSTRAINT issues_status_check;
ALTER TABLE support.issues ADD CONSTRAINT issues_status_check CHECK (status IN (
    'open', 'draft_ready', 'auto_resolved', 'awaiting_approval', 'escalated', 'resolved'));
