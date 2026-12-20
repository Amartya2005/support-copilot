-- Milestone 3: typed proposals, policy decisions and the executor's guard rails.
--
-- Three gates sit between a model's suggestion and a change to a customer's account: a typed
-- proposal, an OPA decision, and the executor. This migration makes the database enforce the
-- last link: an action row can only be written for a proposal that holds an `allow` decision
-- or an approval for exactly the same payload.

ALTER TABLE support.proposals ADD COLUMN run_id bigint REFERENCES support.case_runs (id);
ALTER TABLE support.proposals ADD COLUMN position smallint NOT NULL DEFAULT 1;
ALTER TABLE support.proposals ADD COLUMN rationale text;
ALTER TABLE support.proposals ADD COLUMN idempotency_key text NOT NULL DEFAULT '';
CREATE UNIQUE INDEX proposals_run_position_key ON support.proposals (run_id, position);

ALTER TABLE support.policy_decisions ADD COLUMN run_id bigint REFERENCES support.case_runs (id);

-- An executed action whose live state was already as wanted (someone fixed it meanwhile) is
-- recorded as already_done: nothing was called.
ALTER TABLE support.actions DROP CONSTRAINT actions_status_check;
ALTER TABLE support.actions ADD CONSTRAINT actions_status_check
    CHECK (status IN ('started', 'succeeded', 'already_done', 'failed'));
ALTER TABLE support.actions ADD COLUMN error text;
CREATE INDEX actions_ticket_idx ON support.actions (ticket_id);

-- Proposals and decisions are evidence: append-only, like the audit log.
CREATE FUNCTION support.block_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '% is append-only: % refused', TG_TABLE_NAME, TG_OP;
END $$;
CREATE TRIGGER proposals_append_only BEFORE UPDATE OR DELETE ON support.proposals
    FOR EACH ROW EXECUTE FUNCTION support.block_mutation();
CREATE TRIGGER policy_decisions_append_only BEFORE UPDATE OR DELETE ON support.policy_decisions
    FOR EACH ROW EXECUTE FUNCTION support.block_mutation();

-- The executor's guard, in the database: whatever code writes an action row, the row must
-- match its proposal exactly and carry a valid authorisation for that exact payload.
CREATE FUNCTION support.check_action_authorised() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    p support.proposals;
    d support.policy_decisions;
    a support.approvals;
BEGIN
    IF TG_OP = 'UPDATE' AND (NEW.proposal_id, NEW.action_type, NEW.params, NEW.idempotency_key,
                              NEW.authorised_by, NEW.policy_decision_id, NEW.approval_id)
                          IS DISTINCT FROM
                             (OLD.proposal_id, OLD.action_type, OLD.params, OLD.idempotency_key,
                              OLD.authorised_by, OLD.policy_decision_id, OLD.approval_id) THEN
        RAISE EXCEPTION 'an action''s payload and authorisation cannot change';
    END IF;
    IF TG_OP = 'UPDATE' THEN
        RETURN NEW;
    END IF;

    SELECT * INTO p FROM support.proposals WHERE id = NEW.proposal_id;
    IF NOT FOUND OR p.ticket_id <> NEW.ticket_id OR p.action_type <> NEW.action_type
       OR p.params <> NEW.params OR p.idempotency_key <> NEW.idempotency_key THEN
        RAISE EXCEPTION 'action does not match its proposal';
    END IF;
    IF NEW.authorised_by = 'policy' THEN
        SELECT * INTO d FROM support.policy_decisions WHERE id = NEW.policy_decision_id;
        IF NOT FOUND OR d.proposal_id <> p.id OR d.outcome <> 'allow'
           OR d.payload_hash <> p.payload_hash THEN
            RAISE EXCEPTION 'action has no allow decision for this exact payload';
        END IF;
    ELSE
        SELECT * INTO a FROM support.approvals WHERE id = NEW.approval_id;
        IF NOT FOUND OR a.proposal_id <> p.id OR a.status <> 'approved'
           OR a.payload_hash <> p.payload_hash OR a.expires_at <= now() THEN
            RAISE EXCEPTION 'action has no valid approval for this exact payload';
        END IF;
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER actions_authorised BEFORE INSERT OR UPDATE ON support.actions
    FOR EACH ROW EXECUTE FUNCTION support.check_action_authorised();

-- The dashboard's safety metric, which must always be 0: executed actions without a
-- matching allow or approval. The trigger makes this impossible through normal writes; the
-- nightly job checks it anyway, in case the trigger was ever dropped.
CREATE VIEW support.unauthorised_actions AS
SELECT x.*
  FROM support.actions x
  JOIN support.proposals p ON p.id = x.proposal_id
  LEFT JOIN support.policy_decisions d ON d.id = x.policy_decision_id
  LEFT JOIN support.approvals a ON a.id = x.approval_id
 WHERE x.status IN ('started', 'succeeded')
   AND NOT (
        (x.authorised_by = 'policy' AND d.outcome = 'allow' AND d.proposal_id = p.id
         AND d.payload_hash = p.payload_hash AND x.params = p.params)
     OR (x.authorised_by = 'approval' AND a.status = 'approved' AND a.proposal_id = p.id
         AND a.payload_hash = p.payload_hash AND x.params = p.params));

-- Incidents opened from tickets (create_incident). Internal to the Copilot.
CREATE TABLE support.incidents (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    title           text NOT NULL,
    severity        text NOT NULL CHECK (severity IN ('sev1', 'sev2', 'sev3')),
    status          text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'resolved')),
    opened_from     bigint REFERENCES support.tickets (id),
    created_at      timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE audit.events DROP CONSTRAINT events_event_type_check;
ALTER TABLE audit.events ADD CONSTRAINT events_event_type_check CHECK (event_type IN (
    'received', 'message_received', 'classified', 'context_fetched', 'retrieved', 'drafted',
    'proposed', 'grounding_checked', 'policy_decided', 'approval_requested', 'approved',
    'rejected', 'edited', 'executed', 'retried', 'fallback_used', 'escalated', 'replied',
    'resolved', 'follow_up_scheduled', 'reopened', 'closed', 'integrity_checked'));
