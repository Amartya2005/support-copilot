-- The Copilot's own working data: tickets and everything that happens to them.
--
-- Customer facts (tier, plan, payments) are looked up from the simulated systems. The
-- tier is copied onto the ticket at intake only so that SLA and routing can be explained
-- later, and tier_source records where it came from.

CREATE SCHEMA IF NOT EXISTS support;

CREATE TABLE support.tickets (
    id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    ref                 text GENERATED ALWAYS AS ('T-' || lpad(id::text, 6, '0')) STORED,
    channel             text NOT NULL CHECK (channel IN ('email', 'web_form', 'chat')),
    status              text NOT NULL DEFAULT 'received'
                        CHECK (status IN ('received', 'processing', 'awaiting_approval',
                                          'awaiting_customer', 'escalated', 'resolved', 'closed')),
    subject             text,
    contact_email       text NOT NULL,
    contact_name        text,
    customer_id         text,
    tier                text NOT NULL DEFAULT 'unknown'
                        CHECK (tier IN ('free', 'starter', 'business', 'enterprise', 'unknown')),
    tier_source         text NOT NULL CHECK (tier_source IN ('crm', 'not_found', 'crm_unavailable')),
    priority            text NOT NULL DEFAULT 'normal'
                        CHECK (priority IN ('low', 'normal', 'high', 'urgent')),
    language            text,
    language_confidence real,
    chat_session_id     text,
    queue               text,
    owner               text,
    sla_due_at          timestamptz NOT NULL,
    resolution_kind     text CHECK (resolution_kind IN ('auto', 'human')),
    created_at          timestamptz NOT NULL DEFAULT now(),
    updated_at          timestamptz NOT NULL DEFAULT now(),
    escalated_at        timestamptz,
    resolved_at         timestamptz,
    closed_at           timestamptz
);
CREATE UNIQUE INDEX tickets_ref_key ON support.tickets (ref);
CREATE INDEX tickets_status_idx ON support.tickets (status, sla_due_at);
CREATE INDEX tickets_contact_idx ON support.tickets (lower(contact_email), created_at DESC);
CREATE INDEX tickets_customer_idx ON support.tickets (customer_id, created_at DESC);
CREATE UNIQUE INDEX tickets_chat_session_key ON support.tickets (chat_session_id)
    WHERE chat_session_id IS NOT NULL;

CREATE TABLE support.messages (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    ticket_id     bigint NOT NULL REFERENCES support.tickets (id),
    direction     text NOT NULL CHECK (direction IN ('inbound', 'outbound', 'internal')),
    channel       text NOT NULL CHECK (channel IN ('email', 'web_form', 'chat', 'console')),
    author        text NOT NULL,
    body          text NOT NULL,
    external_id   text,            -- email Message-ID; makes re-delivered mail a no-op
    in_reply_to   text,
    created_at    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX messages_ticket_idx ON support.messages (ticket_id, created_at);
CREATE UNIQUE INDEX messages_external_id_key ON support.messages (external_id)
    WHERE external_id IS NOT NULL;

-- One row per problem found in a ticket. A multi-issue ticket fans out per issue.
CREATE TABLE support.issues (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    ticket_id     bigint NOT NULL REFERENCES support.tickets (id),
    position      smallint NOT NULL,
    category      text NOT NULL,
    product_area  text,
    urgency       text,
    search_query  text,
    summary       text,
    status        text NOT NULL DEFAULT 'open'
                  CHECK (status IN ('open', 'auto_resolved', 'awaiting_approval', 'escalated', 'resolved')),
    route         text,
    confidence    real,
    created_at    timestamptz NOT NULL DEFAULT now(),
    UNIQUE (ticket_id, position)
);

-- A typed action the resolution model proposed. It changes nothing by itself.
CREATE TABLE support.proposals (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    ticket_id     bigint NOT NULL REFERENCES support.tickets (id),
    issue_id      bigint REFERENCES support.issues (id),
    action_type   text NOT NULL CHECK (action_type IN ('refund_duplicate', 'issue_credit', 'restore_access',
                                                       'reset_mfa', 'create_incident', 'change_plan')),
    params        jsonb NOT NULL,
    evidence_ids  text[] NOT NULL DEFAULT '{}',
    payload_hash  text NOT NULL,   -- sha256 of action_type + normalised params
    created_at    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX proposals_ticket_idx ON support.proposals (ticket_id);

-- What OPA said about a proposal, with the exact input it saw.
CREATE TABLE support.policy_decisions (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    proposal_id     bigint NOT NULL REFERENCES support.proposals (id),
    outcome         text NOT NULL CHECK (outcome IN ('allow', 'needs_approval', 'deny')),
    required_role   text,
    reasons         jsonb NOT NULL,
    input           jsonb NOT NULL,
    policy_version  text,
    payload_hash    text NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX policy_decisions_proposal_idx ON support.policy_decisions (proposal_id);

CREATE TABLE support.approvals (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    proposal_id     bigint NOT NULL REFERENCES support.proposals (id),
    ticket_id       bigint NOT NULL REFERENCES support.tickets (id),
    required_role   text NOT NULL,
    status          text NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'approved', 'rejected', 'edited', 'expired')),
    payload_hash    text NOT NULL,   -- the approval is valid only for exactly this payload
    requested_by    text NOT NULL,
    decided_by      text,
    decided_at      timestamptz,
    edited_params   jsonb,
    comment         text,
    expires_at      timestamptz NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now(),
    CHECK (decided_by IS NULL OR decided_by <> requested_by)
);
CREATE INDEX approvals_pending_idx ON support.approvals (required_role, created_at)
    WHERE status = 'pending';

-- Executed actions. The unique idempotency key is what makes a retry a no-op.
CREATE TABLE support.actions (
    id                bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    proposal_id       bigint NOT NULL REFERENCES support.proposals (id),
    ticket_id         bigint NOT NULL REFERENCES support.tickets (id),
    action_type       text NOT NULL,
    params            jsonb NOT NULL,
    idempotency_key   text NOT NULL UNIQUE,
    authorised_by     text NOT NULL CHECK (authorised_by IN ('policy', 'approval')),
    policy_decision_id bigint REFERENCES support.policy_decisions (id),
    approval_id       bigint REFERENCES support.approvals (id),
    status            text NOT NULL CHECK (status IN ('started', 'succeeded', 'failed')),
    result            jsonb,
    created_at        timestamptz NOT NULL DEFAULT now(),
    finished_at       timestamptz,
    CHECK ((authorised_by = 'policy' AND policy_decision_id IS NOT NULL)
        OR (authorised_by = 'approval' AND approval_id IS NOT NULL))
);

CREATE TABLE support.follow_ups (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    ticket_id   bigint NOT NULL REFERENCES support.tickets (id),
    kind        text NOT NULL,
    due_at      timestamptz NOT NULL,
    status      text NOT NULL DEFAULT 'scheduled' CHECK (status IN ('scheduled', 'done', 'cancelled')),
    created_at  timestamptz NOT NULL DEFAULT now()
);
