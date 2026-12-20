-- Milestone 4: people. Staff with roles, approvals that pause a case run, case briefs.

-- Staff ----------------------------------------------------------------------------------
-- The demo's built-in identity store (production swaps in Keycloak). Roles decide which
-- approvals a person may decide; every API call outside intake needs a signed token.
CREATE TABLE support.staff (
    id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    email          text NOT NULL,
    name           text NOT NULL,
    password_hash  text NOT NULL,          -- scrypt$N$r$p$salt$hash
    roles          text[] NOT NULL DEFAULT '{agent}',
    active         boolean NOT NULL DEFAULT true,
    created_at     timestamptz NOT NULL DEFAULT now(),
    CHECK (roles <@ ARRAY['agent', 'support_lead', 'billing_approver', 'account_manager',
                          'incident_manager', 'security', 'manager']::text[]),
    CHECK (cardinality(roles) > 0)
);
CREATE UNIQUE INDEX staff_email_key ON support.staff (lower(email));

-- Approvals ------------------------------------------------------------------------------
ALTER TABLE support.approvals ADD COLUMN run_id bigint REFERENCES support.case_runs (id);
-- An edit becomes a new proposal (which goes back through OPA); this links the two.
ALTER TABLE support.approvals ADD COLUMN edited_proposal_id bigint REFERENCES support.proposals (id);
-- An approval that expired unanswered is asked again of the next tier; this links the two.
ALTER TABLE support.approvals ADD COLUMN escalated_from bigint REFERENCES support.approvals (id);
CREATE INDEX approvals_ticket_idx ON support.approvals (ticket_id);
CREATE INDEX approvals_proposal_idx ON support.approvals (proposal_id, id DESC);
CREATE UNIQUE INDEX approvals_one_pending ON support.approvals (proposal_id) WHERE status = 'pending';

-- A decision is final: once an approval leaves 'pending', nothing about it can change, and
-- what it approves (proposal, payload hash, role, requester) can never change at all.
CREATE FUNCTION support.guard_approval() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'approvals cannot be deleted';
    END IF;
    IF OLD.status <> 'pending' AND NEW.edited_proposal_id IS NOT DISTINCT FROM OLD.edited_proposal_id THEN
        RAISE EXCEPTION 'approval % was already decided (%)', OLD.id, OLD.status;
    END IF;
    IF OLD.status <> 'pending' AND (NEW.status, NEW.decided_by, NEW.decided_at, NEW.edited_params,
                                    NEW.comment) IS DISTINCT FROM
                                   (OLD.status, OLD.decided_by, OLD.decided_at, OLD.edited_params,
                                    OLD.comment) THEN
        RAISE EXCEPTION 'approval % was already decided (%)', OLD.id, OLD.status;
    END IF;
    IF OLD.edited_proposal_id IS NOT NULL
       AND NEW.edited_proposal_id IS DISTINCT FROM OLD.edited_proposal_id THEN
        RAISE EXCEPTION 'approval % is already linked to its edited proposal', OLD.id;
    END IF;
    IF (NEW.proposal_id, NEW.ticket_id, NEW.payload_hash, NEW.required_role, NEW.requested_by,
        NEW.expires_at, NEW.created_at) IS DISTINCT FROM
       (OLD.proposal_id, OLD.ticket_id, OLD.payload_hash, OLD.required_role, OLD.requested_by,
        OLD.expires_at, OLD.created_at) THEN
        RAISE EXCEPTION 'what an approval covers cannot change';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER approvals_guard BEFORE UPDATE OR DELETE ON support.approvals
    FOR EACH ROW EXECUTE FUNCTION support.guard_approval();

-- Case runs can wait (paused on interrupt() for an approval) ------------------------------
ALTER TABLE support.case_runs DROP CONSTRAINT case_runs_status_check;
ALTER TABLE support.case_runs ADD CONSTRAINT case_runs_status_check
    CHECK (status IN ('started', 'waiting', 'completed', 'failed'));
DROP INDEX support.case_runs_one_open_run;
CREATE UNIQUE INDEX case_runs_one_open_run ON support.case_runs (ticket_id)
    WHERE status IN ('started', 'waiting');

-- Case briefs: what the receiving team reads first -----------------------------------------
CREATE TABLE support.case_briefs (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    ticket_id       bigint NOT NULL REFERENCES support.tickets (id),
    run_id          bigint REFERENCES support.case_runs (id),
    queue           text NOT NULL,
    brief           jsonb NOT NULL,      -- the CaseBrief shown to the team
    facts           jsonb NOT NULL,      -- the deterministic facts it was written from
    model           text,                -- NULL: written by code (model unavailable or failed)
    prompt_version  text,
    created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX case_briefs_ticket_idx ON support.case_briefs (ticket_id, created_at DESC);

ALTER TABLE audit.events DROP CONSTRAINT events_event_type_check;
ALTER TABLE audit.events ADD CONSTRAINT events_event_type_check CHECK (event_type IN (
    'received', 'message_received', 'classified', 'context_fetched', 'retrieved', 'drafted',
    'proposed', 'grounding_checked', 'policy_decided', 'approval_requested', 'approved',
    'rejected', 'edited', 'approval_expired', 'executed', 'retried', 'fallback_used', 'escalated',
    'replied', 'resolved', 'follow_up_scheduled', 'reopened', 'closed', 'integrity_checked'));
