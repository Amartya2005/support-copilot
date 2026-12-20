-- Milestone 6: visibility. Trace ids on runs, the time each graph node takes, the notional
-- cost of each model call, change notifications for the live console, and the `metrics`
-- schema: the views the manager dashboard reads.

-- The Langfuse trace of each run (NULL when tracing is off).
ALTER TABLE support.case_runs ADD COLUMN trace_id text;

-- Cost of each model call. compute_ms is the model server's own compute time (prompt and
-- generation) when it reports it, wall time otherwise. gpu_cost_usd prices that time at the
-- reference GPU price; api_cost_usd is what a hosted API would charge for the same tokens.
-- Both are notional: reference prices from config/models.yaml, not a bill.
ALTER TABLE support.model_calls
    ADD COLUMN compute_ms   integer,
    ADD COLUMN gpu_cost_usd numeric(12, 8) NOT NULL DEFAULT 0,
    ADD COLUMN api_cost_usd numeric(12, 8) NOT NULL DEFAULT 0;

-- One row per execution of a graph node. A node paused for approval runs again on resume:
-- the pause is recorded as 'paused', so averages use the 'ok' rows.
CREATE TABLE support.node_timings (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id       bigint REFERENCES support.case_runs (id),
    ticket_id    bigint REFERENCES support.tickets (id),
    node         text NOT NULL,
    issue_id     bigint REFERENCES support.issues (id),
    started_at   timestamptz NOT NULL,
    duration_ms  integer NOT NULL,
    status       text NOT NULL CHECK (status IN ('ok', 'paused', 'error'))
);
CREATE INDEX node_timings_node_time_idx ON support.node_timings (node, started_at);
CREATE INDEX node_timings_ticket_idx ON support.node_timings (ticket_id);

-- The live queue and the approval inbox update over server-sent events: every change to a
-- ticket's place in the queue, or to an approval, is announced on the 'console' channel.
-- The payload names the row only; the console re-reads what it shows, with its own rights.
CREATE FUNCTION support.notify_console() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    -- Through jsonb: PL/pgSQL would reject NEW.ticket_id on a table without that column.
    PERFORM pg_notify('console', json_build_object(
        'kind', TG_ARGV[0], 'id', NEW.id,
        'ticket_id', coalesce((to_jsonb(NEW) ->> 'ticket_id')::bigint, NEW.id))::text);
    RETURN NULL;
END $$;

CREATE TRIGGER tickets_notify_console
    AFTER INSERT OR UPDATE OF status, queue, priority, owner, sla_due_at, sla_stage
    ON support.tickets FOR EACH ROW EXECUTE FUNCTION support.notify_console('ticket');
CREATE TRIGGER approvals_notify_console
    AFTER INSERT OR UPDATE OF status ON support.approvals
    FOR EACH ROW EXECUTE FUNCTION support.notify_console('approval');

-- The metrics ---------------------------------------------------------------------------------
-- Plain views over the support and audit tables: always current, nothing to refresh. At this
-- scale (thousands of tickets a day) they are fast enough; past it, make ticket_facts a
-- materialised view refreshed by the worker.
CREATE SCHEMA metrics;

-- One row per ticket: everything the dashboard groups and counts.
CREATE VIEW metrics.ticket_facts AS
SELECT t.id AS ticket_id,
       t.ref,
       t.channel,
       t.tier,
       t.priority,
       t.status,
       coalesce(cat.category, 'unclassified') AS category,
       t.created_at,
       (t.created_at AT TIME ZONE 'UTC')::date AS day,
       coalesce(t.resolved_at, t.closed_at) AS finished_at,
       t.status IN ('resolved', 'closed') AS finished,
       ev.person_events > 0 AS human_touched,
       ev.escalations > 0 AS escalated,
       -- Auto-resolved: the copilot resolved it and no person took any action on it.
       (t.status IN ('resolved', 'closed') AND t.resolution_kind = 'auto'
        AND ev.person_events = 0) AS auto_resolved,
       CASE WHEN t.status IN ('resolved', 'closed') THEN
            extract(epoch FROM coalesce(t.resolved_at, t.closed_at) - t.created_at) END
           AS handling_seconds,
       extract(epoch FROM ev.first_escalated_at - t.created_at) AS seconds_to_escalation,
       ev.first_escalated_at,
       coalesce(mc.calls, 0) AS model_calls,
       coalesce(mc.input_tokens, 0) AS input_tokens,
       coalesce(mc.output_tokens, 0) AS output_tokens,
       coalesce(mc.compute_ms, 0) AS compute_ms,
       coalesce(mc.gpu_cost_usd, 0) AS gpu_cost_usd,
       coalesce(mc.api_cost_usd, 0) AS api_cost_usd
  FROM support.tickets t
  LEFT JOIN LATERAL (
        SELECT i.category FROM support.issues i
         WHERE i.ticket_id = t.id ORDER BY i.id DESC, i.position LIMIT 1) cat ON true
  LEFT JOIN LATERAL (
        SELECT count(*) FILTER (WHERE e.actor_type = 'person') AS person_events,
               count(*) FILTER (WHERE e.event_type = 'escalated') AS escalations,
               min(e.created_at) FILTER (WHERE e.event_type = 'escalated') AS first_escalated_at
          FROM audit.events e WHERE e.ticket_id = t.id) ev ON true
  LEFT JOIN LATERAL (
        SELECT count(*) AS calls, sum(m.input_tokens) AS input_tokens,
               sum(m.output_tokens) AS output_tokens, sum(m.compute_ms) AS compute_ms,
               sum(m.gpu_cost_usd) AS gpu_cost_usd, sum(m.api_cost_usd) AS api_cost_usd
          FROM support.model_calls m WHERE m.ticket_id = t.id) mc ON true;

-- Every auto-resolution, and whether the customer reopened the ticket within 7 days of it.
-- A resolution counts only if no person acted on the ticket before it (no approval, edit or
-- reply), the same rule as ticket_facts.auto_resolved.
CREATE VIEW metrics.auto_resolutions AS
SELECT e.ticket_id,
       e.created_at AS resolved_at,
       (e.created_at AT TIME ZONE 'UTC')::date AS day,
       EXISTS (SELECT 1 FROM audit.events r
                WHERE r.ticket_id = e.ticket_id AND r.event_type = 'reopened'
                  AND r.created_at > e.created_at
                  AND r.created_at <= e.created_at + interval '7 days') AS reopened_within_7d,
       e.created_at + interval '7 days' <= now() AS window_closed
  FROM audit.events e
 WHERE e.event_type = 'resolved' AND e.payload ->> 'resolution_kind' = 'auto'
   AND NOT EXISTS (SELECT 1 FROM audit.events p
                    WHERE p.ticket_id = e.ticket_id AND p.actor_type = 'person' AND p.id < e.id);

-- How long each decided approval waited, by the role it needed.
CREATE VIEW metrics.approval_waits AS
SELECT a.id AS approval_id,
       a.ticket_id,
       a.required_role,
       a.status,
       a.created_at,
       (a.created_at AT TIME ZONE 'UTC')::date AS day,
       a.decided_at,
       extract(epoch FROM coalesce(a.decided_at, now()) - a.created_at) AS wait_seconds,
       a.status <> 'pending' AS decided
  FROM support.approvals a;

-- Why tickets went to a person: one row per escalation.
CREATE VIEW metrics.exceptions AS
SELECT e.ticket_id,
       e.created_at,
       (e.created_at AT TIME ZONE 'UTC')::date AS day,
       coalesce(e.payload ->> 'code', 'unspecified') AS code,
       e.payload ->> 'queue' AS queue,
       e.actor_id AS raised_by
  FROM audit.events e
 WHERE e.event_type = 'escalated';

-- Time per stage: each graph node's completed executions.
CREATE VIEW metrics.stage_times AS
SELECT n.node, n.started_at, (n.started_at AT TIME ZONE 'UTC')::date AS day,
       n.duration_ms, n.ticket_id, n.issue_id
  FROM support.node_timings n
 WHERE n.status = 'ok';

-- The first grounding check of each issue in each run: did the first draft pass?
CREATE VIEW metrics.first_grounding AS
SELECT DISTINCT ON (e.ticket_id, e.payload ->> 'issue_id')
       e.ticket_id,
       (e.payload ->> 'issue_id')::bigint AS issue_id,
       e.created_at,
       (e.created_at AT TIME ZONE 'UTC')::date AS day,
       (e.payload ->> 'passed')::boolean AS passed
  FROM audit.events e
 WHERE e.event_type = 'grounding_checked'
 ORDER BY e.ticket_id, e.payload ->> 'issue_id', e.created_at, e.seq;

-- Must always be 0. See support.unauthorised_actions (migration 0007).
CREATE VIEW metrics.unauthorised_actions AS
SELECT x.id AS action_id, x.ticket_id, x.action_type, x.created_at
  FROM support.unauthorised_actions x;
