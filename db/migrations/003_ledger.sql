-- Schema "ledger": written only by the checker. It reads "ops" and never writes to it.
CREATE SCHEMA IF NOT EXISTS ledger;

CREATE TABLE ledger.reconcile_runs (
    id          bigserial PRIMARY KEY,
    call_id     text NOT NULL,
    trigger     text NOT NULL,
    started_at  timestamptz NOT NULL DEFAULT now(),
    ended_at    timestamptz,
    error       text
);

-- Something the caller was told.
CREATE TABLE ledger.claims (
    id          bigserial PRIMARY KEY,
    call_id     text NOT NULL,
    kind        text NOT NULL,     -- booked, rescheduled, cancelled, callback, transfer, price
    source      text NOT NULL,     -- tool_say, extraction, transcript
    stated      jsonb NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX claims_call_idx ON ledger.claims (call_id);

-- What actually exists.
CREATE TABLE ledger.evidence (
    id          bigserial PRIMARY KEY,
    claim_id    bigint NOT NULL REFERENCES ledger.claims(id) ON DELETE CASCADE,
    system      text NOT NULL,     -- bookings, calendar, sheet, tasks, tool_calls, transfer_events
    found       boolean NOT NULL,
    observed    jsonb,
    checked_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE ledger.verdicts (
    id          bigserial PRIMARY KEY,
    call_id     text NOT NULL,
    claim_id    bigint REFERENCES ledger.claims(id) ON DELETE CASCADE,
    verdict     text NOT NULL CHECK (verdict IN
                ('kept', 'broken', 'mismatch', 'unreported_action', 'repaired', 'unverifiable')),
    reason      text,
    field       text,
    created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX verdicts_call_idx ON ledger.verdicts (call_id);

CREATE TABLE ledger.call_qa (
    call_id     text PRIMARY KEY,
    score       int,
    report      jsonb NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE ledger.gate_runs (
    id          bigserial PRIMARY KEY,
    build_hash  text NOT NULL,
    layer       int NOT NULL,
    passed      int NOT NULL,
    total       int NOT NULL,
    flaky       int NOT NULL DEFAULT 0,
    started_at  timestamptz NOT NULL DEFAULT now(),
    ended_at    timestamptz
);

CREATE TABLE ledger.gate_results (
    id          bigserial PRIMARY KEY,
    run_id      bigint NOT NULL REFERENCES ledger.gate_runs(id) ON DELETE CASCADE,
    case_name   text NOT NULL,
    attempt     int NOT NULL,
    passed      boolean NOT NULL,
    detail      jsonb
);

CREATE TABLE ledger.metrics_daily (
    day        date NOT NULL,
    tenant_id  text NOT NULL,
    origin     text NOT NULL,
    metrics    jsonb NOT NULL,
    PRIMARY KEY (day, tenant_id, origin)
);

CREATE TABLE ledger.heartbeats (
    source   text PRIMARY KEY,
    seen_at  timestamptz NOT NULL DEFAULT now()
);
