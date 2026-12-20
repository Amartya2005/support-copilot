-- Privileges, re-applied after every migration run (idempotent), so tables added by a
-- migration or by a library (Procrastinate, later LangGraph) are always covered.

-- The simulated company systems: mock_systems only.
REVOKE ALL ON SCHEMA crm, billing, subs, entitlements FROM PUBLIC;
GRANT USAGE ON SCHEMA crm, billing, subs, entitlements TO mock_systems;
GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA crm, billing, subs, entitlements TO mock_systems;

-- The Copilot's own data.
GRANT USAGE ON SCHEMA support, kb TO copilot_app;
GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA support TO copilot_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA kb TO copilot_app;

-- Audit: insert and read, never update or delete.
REVOKE ALL ON SCHEMA audit FROM PUBLIC;
GRANT USAGE ON SCHEMA audit TO copilot_app;
REVOKE ALL ON audit.events FROM copilot_app;
GRANT SELECT, INSERT ON audit.events TO copilot_app;
GRANT EXECUTE ON FUNCTION audit.verify_chain(text), audit.event_hash(text, text, integer, timestamptz, text, text, text, jsonb, text) TO copilot_app;

-- Procrastinate (job queue) lives in the public schema.
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO copilot_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO copilot_app;
GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA public TO copilot_app;

-- Milestone 6: the dashboard's metric views, read-only.
GRANT USAGE ON SCHEMA metrics TO copilot_app;
GRANT SELECT ON ALL TABLES IN SCHEMA metrics TO copilot_app;
