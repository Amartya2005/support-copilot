-- Milestone 5: replies are delivered (email through SMTP, chat through the widget), SLA
-- timers warn and escalate, and follow-ups close quiet tickets or check that a fix held.

-- Outbound delivery. external_id of an outbound email is the Message-ID we generate, so a
-- customer's reply threads back onto the ticket through In-Reply-To.
ALTER TABLE support.messages
    ADD COLUMN delivery_status   text CHECK (delivery_status IN ('pending', 'sent', 'failed')),
    ADD COLUMN delivery_attempts smallint NOT NULL DEFAULT 0,
    ADD COLUMN delivery_error    text,
    ADD COLUMN delivered_at      timestamptz,
    ADD COLUMN recipient         text,
    ADD COLUMN subject           text;
-- Only an outbound message is delivered (outbound rows from before this milestone have none).
ALTER TABLE support.messages ADD CONSTRAINT messages_delivery_only_outbound
    CHECK (delivery_status IS NULL OR direction = 'outbound');
CREATE INDEX messages_pending_delivery_idx ON support.messages (id) WHERE delivery_status = 'pending';

-- SLA timers: the last stage recorded (50 and 80 warn, 100 is a breach), so a timer that runs
-- twice records nothing twice. The clock starts at sla_started_at: the ticket's creation, or
-- the moment the customer answered or reopened it.
ALTER TABLE support.tickets
    ADD COLUMN sla_started_at timestamptz,
    ADD COLUMN sla_stage smallint NOT NULL DEFAULT 0 CHECK (sla_stage IN (0, 50, 80, 100)),
    ADD COLUMN sla_breached_at timestamptz;
UPDATE support.tickets SET sla_started_at = created_at;
ALTER TABLE support.tickets ALTER COLUMN sla_started_at SET NOT NULL,
    ALTER COLUMN sla_started_at SET DEFAULT now();

-- Follow-ups: what each one is for, and what it found.
ALTER TABLE support.follow_ups
    ADD COLUMN run_id     bigint REFERENCES support.case_runs (id),
    ADD COLUMN detail     jsonb NOT NULL DEFAULT '{}',
    ADD COLUMN outcome    text,
    ADD COLUMN decided_at timestamptz;
ALTER TABLE support.follow_ups ADD CONSTRAINT follow_ups_kind_check
    CHECK (kind IN ('close_if_quiet', 'confirm_access'));
CREATE INDEX follow_ups_ticket_idx ON support.follow_ups (ticket_id, status);

ALTER TABLE audit.events DROP CONSTRAINT events_event_type_check;
ALTER TABLE audit.events ADD CONSTRAINT events_event_type_check CHECK (event_type IN (
    'received', 'message_received', 'classified', 'context_fetched', 'retrieved', 'drafted',
    'proposed', 'grounding_checked', 'policy_decided', 'approval_requested', 'approved',
    'rejected', 'edited', 'approval_expired', 'executed', 'retried', 'fallback_used', 'escalated',
    'replied', 'resolved', 'follow_up_scheduled', 'reopened', 'closed', 'integrity_checked',
    'delivered', 'delivery_failed', 'sla_warning', 'sla_breached', 'follow_up_done'));
