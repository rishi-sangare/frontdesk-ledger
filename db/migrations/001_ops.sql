-- Schema "ops": everything the front desk writes. n8n is the only writer.
CREATE EXTENSION IF NOT EXISTS btree_gist;
CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE SCHEMA IF NOT EXISTS ops;

CREATE TABLE ops.tenants (
    id          text PRIMARY KEY,
    name        text NOT NULL,
    timezone    text NOT NULL,
    ref_prefix  text NOT NULL CHECK (ref_prefix ~ '^[A-Z]{2,3}$'),
    config      jsonb NOT NULL,
    chaos       boolean NOT NULL DEFAULT false,
    updated_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE ops.crews (
    tenant_id  text NOT NULL REFERENCES ops.tenants(id) ON DELETE CASCADE,
    id         text NOT NULL,
    name       text NOT NULL,
    active     boolean NOT NULL DEFAULT true,
    PRIMARY KEY (tenant_id, id)
);

CREATE TABLE ops.service_zips (
    tenant_id  text NOT NULL REFERENCES ops.tenants(id) ON DELETE CASCADE,
    zip        text NOT NULL CHECK (zip ~ '^[0-9]{5}$'),
    PRIMARY KEY (tenant_id, zip)
);

-- Phone numbers are never stored in the clear: a hash for matching, last 2 digits for display.
CREATE TABLE ops.customers (
    id           bigserial PRIMARY KEY,
    tenant_id    text NOT NULL REFERENCES ops.tenants(id) ON DELETE CASCADE,
    phone_hash   text NOT NULL,
    phone_last2  text NOT NULL,
    first_name   text,
    opted_out    boolean NOT NULL DEFAULT false,
    created_at   timestamptz NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, phone_hash)
);

CREATE SEQUENCE ops.booking_ref_seq START 1042;

CREATE TABLE ops.bookings (
    id            bigserial PRIMARY KEY,
    ref           text NOT NULL UNIQUE,
    tenant_id     text NOT NULL REFERENCES ops.tenants(id),
    customer_id   bigint NOT NULL REFERENCES ops.customers(id),
    crew_id       text NOT NULL,
    during        tstzrange NOT NULL,
    job_type      text NOT NULL,
    issue         text,
    address       text,
    zip           text NOT NULL,
    status        text NOT NULL DEFAULT 'confirmed'
                  CHECK (status IN ('confirmed', 'cancelled', 'completed')),
    call_id       text,
    build_hash    text,
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now(),
    cancelled_at  timestamptz,
    FOREIGN KEY (tenant_id, crew_id) REFERENCES ops.crews(tenant_id, id),
    -- The double-booking guard. Two live bookings for the same crew can never overlap,
    -- no matter how many callers or retries arrive at once.
    CONSTRAINT bookings_no_overlap EXCLUDE USING gist (
        tenant_id WITH =, crew_id WITH =, during WITH &&
    ) WHERE (status = 'confirmed')
);
CREATE INDEX bookings_customer_idx ON ops.bookings (customer_id, status);
CREATE INDEX bookings_call_idx ON ops.bookings (call_id);

-- Time the crews are not available for reasons the agent did not create
-- (events a human put in the calendar, imported by the drift watch).
CREATE TABLE ops.busy_blocks (
    id           bigserial PRIMARY KEY,
    tenant_id    text NOT NULL REFERENCES ops.tenants(id) ON DELETE CASCADE,
    crew_id      text,              -- NULL blocks every crew
    during       tstzrange NOT NULL,
    source       text NOT NULL DEFAULT 'calendar',
    external_id  text,
    created_at   timestamptz NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, source, external_id)
);
CREATE INDEX busy_blocks_during_idx ON ops.busy_blocks USING gist (tenant_id, during);

-- One row per (call, action). A retry with the same key gets the stored answer back.
CREATE TABLE ops.booking_attempts (
    idem_key    text PRIMARY KEY,
    tenant_id   text NOT NULL,
    call_id     text NOT NULL,
    action      text NOT NULL,
    result      jsonb,
    created_at  timestamptz NOT NULL DEFAULT now()
);

-- Jobs for the mirrors (Google Calendar, the CRM sheet). Written in the same
-- transaction as the booking, delivered afterwards, off the live call.
CREATE TABLE ops.outbox (
    id               bigserial PRIMARY KEY,
    tenant_id        text NOT NULL,
    booking_id       bigint NOT NULL REFERENCES ops.bookings(id),
    kind             text NOT NULL CHECK (kind IN ('calendar', 'sheet')),
    action           text NOT NULL CHECK (action IN ('upsert', 'delete')),
    status           text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'done', 'dead')),
    attempts         int NOT NULL DEFAULT 0,
    next_attempt_at  timestamptz NOT NULL DEFAULT now(),
    last_error       text,
    created_at       timestamptz NOT NULL DEFAULT now(),
    done_at          timestamptz
);
CREATE INDEX outbox_pending_idx ON ops.outbox (next_attempt_at) WHERE status = 'pending';

CREATE TABLE ops.receipts (
    id           bigserial PRIMARY KEY,
    outbox_id    bigint NOT NULL REFERENCES ops.outbox(id),
    booking_id   bigint NOT NULL REFERENCES ops.bookings(id),
    kind         text NOT NULL,
    external_id  text,
    readback     jsonb,
    created_at   timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE ops.calls (
    call_id               text PRIMARY KEY,
    tenant_id             text NOT NULL,
    channel               text NOT NULL CHECK (channel IN ('phone', 'web')),
    origin                text NOT NULL DEFAULT 'organic'
                          CHECK (origin IN ('organic', 'injected', 'simulated')),
    caller_last2          text,
    started_at            timestamptz,
    ended_at              timestamptz,
    duration_ms           int,
    disconnection_reason  text,
    cost_cents            numeric(10, 3),
    latency               jsonb,
    extraction            jsonb,
    build_hash            text,
    created_at            timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE ops.call_events (
    id           bigserial PRIMARY KEY,
    call_id      text NOT NULL,
    event        text NOT NULL,
    payload      jsonb NOT NULL,
    received_at  timestamptz NOT NULL DEFAULT now(),
    UNIQUE (event, call_id)
);

CREATE TABLE ops.tool_calls (
    id           bigserial PRIMARY KEY,
    call_id      text NOT NULL,
    tenant_id    text NOT NULL,
    tool         text NOT NULL,
    args_hash    text,
    result_code  text NOT NULL,
    ok           boolean NOT NULL,
    say          text,
    ms           int,
    created_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX tool_calls_call_idx ON ops.tool_calls (call_id);

-- Things a human has to do: call-backs, escalations.
CREATE TABLE ops.tasks (
    id               bigserial PRIMARY KEY,
    tenant_id        text NOT NULL,
    call_id          text,
    kind             text NOT NULL,
    summary          text NOT NULL,
    urgency          text NOT NULL DEFAULT 'normal' CHECK (urgency IN ('normal', 'urgent')),
    due_at           timestamptz NOT NULL,
    acknowledged_at  timestamptz,
    done_at          timestamptz,
    created_at       timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE ops.messages (
    id          bigserial PRIMARY KEY,
    tenant_id   text NOT NULL,
    call_id     text,
    channel     text NOT NULL,
    audience    text NOT NULL CHECK (audience IN ('owner', 'customer')),
    recipient   text,
    template    text NOT NULL,
    body        text NOT NULL,
    status      text NOT NULL CHECK (status IN ('queued', 'sent', 'held_demo', 'failed')),
    dedupe_key  text UNIQUE,
    error       text,
    created_at  timestamptz NOT NULL DEFAULT now(),
    sent_at     timestamptz
);

CREATE TABLE ops.sequences (
    id           bigserial PRIMARY KEY,
    tenant_id    text NOT NULL,
    customer_id  bigint REFERENCES ops.customers(id),
    call_id      text,
    kind         text NOT NULL,
    step         int NOT NULL DEFAULT 0,
    status       text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'stopped', 'finished')),
    stop_reason  text,
    created_at   timestamptz NOT NULL DEFAULT now(),
    updated_at   timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE ops.leads (
    id            bigserial PRIMARY KEY,
    tenant_id     text NOT NULL,
    first_name    text,
    issue         text,
    consent_text  text NOT NULL,
    consent_at    timestamptz NOT NULL,
    call_id       text,
    ring_ms       int,
    created_at    timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE ops.faults (
    id          bigserial PRIMARY KEY,
    tenant_id   text NOT NULL,
    fault       text NOT NULL,
    scope       text NOT NULL,          -- a web-call token or 'admin'
    expires_at  timestamptz NOT NULL,
    used_at     timestamptz,
    created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE ops.incidents (
    id          bigserial PRIMARY KEY,
    tenant_id   text NOT NULL,
    call_id     text,
    kind        text NOT NULL,
    summary     text NOT NULL,
    injected    boolean NOT NULL DEFAULT false,
    status      text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'repaired', 'unattended', 'closed')),
    opened_at   timestamptz NOT NULL DEFAULT now(),
    closed_at   timestamptz
);

CREATE TABLE ops.incident_events (
    id           bigserial PRIMARY KEY,
    incident_id  bigint NOT NULL REFERENCES ops.incidents(id) ON DELETE CASCADE,
    step         text NOT NULL,
    detail       jsonb,
    at           timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE ops.sync_log (
    id          bigserial PRIMARY KEY,
    tenant_id   text NOT NULL,
    job         text NOT NULL,
    ok          boolean NOT NULL,
    checked     int NOT NULL DEFAULT 0,
    fixed       int NOT NULL DEFAULT 0,
    detail      jsonb,
    started_at  timestamptz NOT NULL DEFAULT now(),
    ended_at    timestamptz
);

CREATE TABLE ops.security_events (
    id      bigserial PRIMARY KEY,
    kind    text NOT NULL,
    detail  jsonb,
    at      timestamptz NOT NULL DEFAULT now()
);

-- Replay guard for signed webhooks: a signature is accepted once.
CREATE TABLE ops.seen_signatures (
    digest   text PRIMARY KEY,
    seen_at  timestamptz NOT NULL DEFAULT now()
);
