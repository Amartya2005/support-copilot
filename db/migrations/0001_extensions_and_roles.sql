-- Extensions and database roles.
--
-- Three roles, three levels of trust:
--   owner (POSTGRES_USER)  runs migrations and seeding; never used by a running service.
--   copilot_app            the API and worker. Reads and writes the support schema, can only
--                          INSERT and SELECT on audit.events, and cannot see the simulated
--                          company systems at all: it reaches them through their HTTP adapters.
--   mock_systems           the simulated CRM, billing, subscription and entitlement services.
--                          Sees only their own schemas.
--
-- Passwords are set by the migration runner from environment variables, never stored here.

CREATE EXTENSION IF NOT EXISTS vector;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'copilot_app') THEN
        CREATE ROLE copilot_app LOGIN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mock_systems') THEN
        CREATE ROLE mock_systems LOGIN;
    END IF;
END
$$;
