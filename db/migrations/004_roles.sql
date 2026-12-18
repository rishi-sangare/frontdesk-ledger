-- Two database roles, so the checker cannot change what it checks.
--   n8n_rw    reads and writes ops (the front desk).
--   ledger_ro reads ops, writes only ledger (the checker).
-- Roles are created without a password here. `make roles` sets passwords from .env.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'n8n_rw') THEN
        CREATE ROLE n8n_rw NOLOGIN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ledger_ro') THEN
        CREATE ROLE ledger_ro NOLOGIN;
    END IF;
END $$;

GRANT USAGE ON SCHEMA ops TO n8n_rw, ledger_ro;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA ops TO n8n_rw;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA ops TO n8n_rw;
GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA ops TO n8n_rw;
GRANT SELECT ON ALL TABLES IN SCHEMA ops TO ledger_ro;

GRANT USAGE ON SCHEMA ledger TO ledger_ro;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA ledger TO ledger_ro;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA ledger TO ledger_ro;
-- n8n may read verdicts (to run repairs) but not write them.
GRANT USAGE ON SCHEMA ledger TO n8n_rw;
GRANT SELECT ON ALL TABLES IN SCHEMA ledger TO n8n_rw;

ALTER DEFAULT PRIVILEGES IN SCHEMA ops GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO n8n_rw;
ALTER DEFAULT PRIVILEGES IN SCHEMA ops GRANT USAGE, SELECT ON SEQUENCES TO n8n_rw;
ALTER DEFAULT PRIVILEGES IN SCHEMA ops GRANT EXECUTE ON FUNCTIONS TO n8n_rw;
ALTER DEFAULT PRIVILEGES IN SCHEMA ops GRANT SELECT ON TABLES TO ledger_ro;
ALTER DEFAULT PRIVILEGES IN SCHEMA ledger GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO ledger_ro;
ALTER DEFAULT PRIVILEGES IN SCHEMA ledger GRANT USAGE, SELECT ON SEQUENCES TO ledger_ro;
ALTER DEFAULT PRIVILEGES IN SCHEMA ledger GRANT SELECT ON TABLES TO n8n_rw;

-- The checker's health check reports how many migrations are applied.
GRANT SELECT ON public.schema_migrations TO ledger_ro;
