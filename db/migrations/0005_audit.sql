-- Audit trail: the business record of every decision. Complete, permanent, tamper-evident.
--
-- * Append-only by permission: copilot_app gets INSERT and SELECT only (see grants.sql),
--   and triggers block UPDATE, DELETE and TRUNCATE for every role, the owner included.
-- * Hash chain per ticket: sequence number, previous hash and hash are computed here in the
--   database, inside the inserting transaction, so the application cannot forge them.
-- * Same transaction as the change: callers insert the event in the transaction that
--   changes the ticket, so an action never exists without its record, nor the reverse.

CREATE SCHEMA IF NOT EXISTS audit;

CREATE TABLE audit.events (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    chain_key   text NOT NULL,          -- 'ticket:<id>' or 'system'
    ticket_id   bigint REFERENCES support.tickets (id),
    seq         integer NOT NULL,
    created_at  timestamptz NOT NULL,
    actor_type  text NOT NULL CHECK (actor_type IN ('system', 'node', 'person')),
    actor_id    text NOT NULL,
    event_type  text NOT NULL CHECK (event_type IN (
                    'received', 'message_received', 'classified', 'context_fetched', 'retrieved',
                    'proposed', 'grounding_checked', 'policy_decided', 'approval_requested',
                    'approved', 'rejected', 'edited', 'executed', 'retried', 'fallback_used',
                    'escalated', 'replied', 'follow_up_scheduled', 'reopened', 'closed',
                    'integrity_checked')),
    payload     jsonb NOT NULL DEFAULT '{}'::jsonb,
    trace_id    text,                   -- Langfuse trace, when tracing is on
    prev_hash   text,
    hash        text NOT NULL,
    UNIQUE (chain_key, seq)
);
CREATE INDEX events_ticket_idx ON audit.events (ticket_id, seq) WHERE ticket_id IS NOT NULL;
CREATE INDEX events_type_time_idx ON audit.events (event_type, created_at);

-- The hash covers every field a reader relies on. Fields are joined with the ASCII unit
-- separator, and the timestamp is rendered in UTC so the session time zone cannot change it.
CREATE FUNCTION audit.event_hash(
    p_prev_hash  text,
    p_chain_key  text,
    p_seq        integer,
    p_created_at timestamptz,
    p_actor_type text,
    p_actor_id   text,
    p_event_type text,
    p_payload    jsonb,
    p_trace_id   text
) RETURNS text
LANGUAGE sql STABLE
AS $$
    SELECT encode(sha256(convert_to(concat_ws(chr(31),
        coalesce(p_prev_hash, ''),
        p_chain_key,
        p_seq::text,
        to_char(p_created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
        p_actor_type,
        p_actor_id,
        p_event_type,
        p_payload::text,
        coalesce(p_trace_id, '')
    ), 'UTF8')), 'hex')
$$;

CREATE FUNCTION audit.events_before_insert() RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    last_seq  integer;
    last_hash text;
BEGIN
    NEW.chain_key := CASE WHEN NEW.ticket_id IS NULL THEN 'system'
                          ELSE 'ticket:' || NEW.ticket_id END;
    -- Serialise appends per chain so two writers can never take the same sequence number.
    PERFORM pg_advisory_xact_lock(hashtextextended(NEW.chain_key, 0));

    SELECT e.seq, e.hash INTO last_seq, last_hash
      FROM audit.events e
     WHERE e.chain_key = NEW.chain_key
     ORDER BY e.seq DESC
     LIMIT 1;

    NEW.seq        := coalesce(last_seq, 0) + 1;
    NEW.prev_hash  := last_hash;
    NEW.created_at := clock_timestamp();
    NEW.hash       := audit.event_hash(NEW.prev_hash, NEW.chain_key, NEW.seq, NEW.created_at,
                                       NEW.actor_type, NEW.actor_id, NEW.event_type,
                                       NEW.payload, NEW.trace_id);
    RETURN NEW;
END;
$$;

CREATE TRIGGER events_chain
    BEFORE INSERT ON audit.events
    FOR EACH ROW EXECUTE FUNCTION audit.events_before_insert();

CREATE FUNCTION audit.block_mutation() RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION 'audit.events is append-only: % is not allowed', TG_OP
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE TRIGGER events_no_update_delete
    BEFORE UPDATE OR DELETE ON audit.events
    FOR EACH ROW EXECUTE FUNCTION audit.block_mutation();

CREATE TRIGGER events_no_truncate
    BEFORE TRUNCATE ON audit.events
    FOR EACH STATEMENT EXECUTE FUNCTION audit.block_mutation();

-- Re-walks one chain and returns every problem found; an empty result means intact.
-- Run nightly over all chains by the worker's verify_audit_chains task.
CREATE FUNCTION audit.verify_chain(p_chain_key text)
RETURNS TABLE (seq integer, problem text)
LANGUAGE plpgsql STABLE
AS $$
DECLARE
    r             audit.events%ROWTYPE;
    expected_seq  integer := 1;
    expected_prev text := NULL;
BEGIN
    FOR r IN SELECT * FROM audit.events e WHERE e.chain_key = p_chain_key ORDER BY e.seq LOOP
        IF r.seq <> expected_seq THEN
            seq := r.seq; problem := format('sequence gap: expected %s', expected_seq); RETURN NEXT;
        END IF;
        IF r.prev_hash IS DISTINCT FROM expected_prev THEN
            seq := r.seq; problem := 'prev_hash does not match the previous event'; RETURN NEXT;
        END IF;
        IF r.hash <> audit.event_hash(r.prev_hash, r.chain_key, r.seq, r.created_at, r.actor_type,
                                      r.actor_id, r.event_type, r.payload, r.trace_id) THEN
            seq := r.seq; problem := 'hash does not match event contents'; RETURN NEXT;
        END IF;
        expected_seq  := r.seq + 1;
        expected_prev := r.hash;
    END LOOP;
END;
$$;
