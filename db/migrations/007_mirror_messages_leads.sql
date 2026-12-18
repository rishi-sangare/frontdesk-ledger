-- Everything off the call path: the calendar and sheet mirror, drift between the mirror and
-- the bookings, messages to the owner, follow-ups, reminders, the daily digest, and leads
-- who ask to be called back.

CREATE TABLE ops.settings (
    key    text PRIMARY KEY,
    value  text NOT NULL
);

ALTER TABLE ops.messages ADD COLUMN attempts int NOT NULL DEFAULT 0,
                         ADD COLUMN next_attempt_at timestamptz NOT NULL DEFAULT now();
ALTER TABLE ops.leads    ADD COLUMN token text NOT NULL UNIQUE DEFAULT replace(gen_random_uuid()::text, '-', '');
ALTER TABLE ops.sequences ADD CONSTRAINT sequences_one_per_call UNIQUE (call_id, kind);
ALTER TABLE ledger.web_calls ADD COLUMN lead text;

-- The stand-in mirror: what the ledger service keeps when no Google account is connected.
-- Same contract as the real one, so the mirror and drift workflows run the same either way.
CREATE TABLE ledger.standin_mirror (
    kind         text NOT NULL CHECK (kind IN ('calendar', 'sheet')),
    tenant_id    text NOT NULL,
    external_id  text NOT NULL,
    ref          text,
    data         jsonb NOT NULL,
    updated_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (kind, tenant_id, external_id)
);

-- ------------------------------------------------------------------ W3 mirror outbox
-- Take rows that are due. Each is leased: the next attempt is pushed out before the call is
-- made, so a workflow that dies mid-way retries later instead of never.
-- What is sent is the booking as it is now, not as it was when the row was queued.
-- No name, phone number or street address ever goes to the mirror.
CREATE FUNCTION ops.outbox_claim(p_limit int DEFAULT 10)
RETURNS TABLE (outbox_id bigint, url text, payload jsonb)
LANGUAGE plpgsql AS $$
DECLARE
    v_url text := (SELECT value FROM ops.settings WHERE key = 'mirror_url');
BEGIN
    IF v_url IS NULL THEN
        RETURN;
    END IF;
    RETURN QUERY
    WITH due AS (
        SELECT o.id FROM ops.outbox o
        WHERE o.status = 'pending' AND o.next_attempt_at <= now()
        ORDER BY o.id LIMIT p_limit
        FOR UPDATE SKIP LOCKED
    ), leased AS (
        UPDATE ops.outbox o
        SET attempts = o.attempts + 1,
            next_attempt_at = now() + make_interval(secs => 30 * power(2, o.attempts))
        FROM due WHERE o.id = due.id
        RETURNING o.id, o.kind, o.booking_id
    )
    SELECT l.id, v_url, jsonb_build_object(
        'action', CASE WHEN l.kind = 'calendar' AND b.status <> 'confirmed' THEN 'delete' ELSE 'upsert' END,
        'kind', l.kind, 'tenant', b.tenant_id, 'ref', b.ref, 'status', b.status,
        'start', lower(b.during), 'end', upper(b.during), 'crew', b.crew_id,
        'job_type', b.job_type, 'zip', b.zip,
        'title', initcap(b.job_type) || ' visit ' || b.ref || ' (' || b.crew_id || ')')
    FROM leased l JOIN ops.bookings b ON b.id = l.booking_id
    ORDER BY l.id;
END;
$$;

-- The answer from the mirror. A success only counts if what the mirror read back matches the
-- booking. After five failures the row is dead and an incident is opened.
CREATE FUNCTION ops.outbox_result(p_id bigint, p_ok boolean, p_external_id text, p_readback jsonb, p_error text)
RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE
    o ops.outbox;
    b ops.bookings;
    v_error text := left(nullif(p_error, ''), 300);
BEGIN
    SELECT * INTO o FROM ops.outbox WHERE id = p_id FOR UPDATE;
    IF NOT FOUND OR o.status <> 'pending' THEN
        RETURN jsonb_build_object('status', coalesce(o.status, 'unknown'));
    END IF;
    SELECT * INTO b FROM ops.bookings WHERE id = o.booking_id;

    IF coalesce(p_ok, false) AND v_error IS NULL THEN
        IF p_readback->>'ref' IS DISTINCT FROM b.ref THEN
            v_error := 'read-back has another reference';
        ELSIF b.status = 'confirmed' AND (p_readback->>'start') IS NOT NULL
              AND (p_readback->>'start')::timestamptz <> lower(b.during) THEN
            v_error := 'read-back has another start time';
        END IF;
    ELSE
        v_error := coalesce(v_error, 'the mirror did not confirm');
    END IF;

    IF v_error IS NULL THEN
        UPDATE ops.outbox SET status = 'done', done_at = now(), last_error = NULL WHERE id = p_id;
        INSERT INTO ops.receipts (outbox_id, booking_id, kind, external_id, readback)
        VALUES (p_id, o.booking_id, o.kind, p_external_id, p_readback);
        RETURN jsonb_build_object('status', 'done');
    END IF;

    IF o.attempts >= 5 THEN
        UPDATE ops.outbox SET status = 'dead', last_error = v_error WHERE id = p_id;
        INSERT INTO ops.incidents (tenant_id, call_id, kind, summary, status, claim)
        VALUES (o.tenant_id, b.call_id, 'mirror_dead',
                'The ' || o.kind || ' mirror failed five times for ' || b.ref || '. The booking itself is unaffected.',
                'open', jsonb_build_object('ref', b.ref, 'outbox_id', p_id));
        RETURN jsonb_build_object('status', 'dead', 'error', v_error);
    END IF;
    UPDATE ops.outbox SET last_error = v_error WHERE id = p_id;
    RETURN jsonb_build_object('status', 'retry', 'error', v_error);
END;
$$;

-- ------------------------------------------------------------------ W9 drift watch
-- p_listing is what the mirror holds for the next two weeks:
--   { "calendar": [ { external_id, ref, start, end } ], "sheet": [ { ref, status, start } ] }
-- Missing and never mirrored: queue it. Mirrored before and now moved or gone: a person
-- changed the calendar, so open an incident and a task, and leave their change alone.
-- An event with no reference: someone blocked that time by hand, so stop offering it.
CREATE FUNCTION ops.drift_check(p_tenant text, p_listing jsonb, p_now timestamptz DEFAULT now())
RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE
    t        ops.tenants;
    b        ops.bookings;
    ev       jsonb;
    v_cal    jsonb := coalesce(p_listing->'calendar', '[]'::jsonb);
    v_checked int := 0; v_fixed int := 0; v_incidents int := 0; v_blocks int := 0;
    v_what   text;
    v_seen   text[] := '{}';
BEGIN
    SELECT * INTO t FROM ops.tenants WHERE id = p_tenant;
    IF NOT FOUND THEN
        RETURN jsonb_build_object('error', 'unknown tenant');
    END IF;

    FOR b IN
        SELECT * FROM ops.bookings
        WHERE tenant_id = p_tenant AND status = 'confirmed'
          AND lower(during) >= p_now AND lower(during) < p_now + interval '14 days'
        ORDER BY id
    LOOP
        v_checked := v_checked + 1;
        SELECT e INTO ev FROM jsonb_array_elements(v_cal) e WHERE e->>'ref' = b.ref LIMIT 1;
        v_what := CASE WHEN ev IS NULL THEN 'missing'
                       WHEN (ev->>'start')::timestamptz <> lower(b.during) THEN 'moved' END;
        CONTINUE WHEN v_what IS NULL;
        -- still on its way to the mirror: not drift
        CONTINUE WHEN EXISTS (SELECT 1 FROM ops.outbox o
                              WHERE o.booking_id = b.id AND o.kind = 'calendar' AND o.status = 'pending');
        IF NOT EXISTS (SELECT 1 FROM ops.receipts r WHERE r.booking_id = b.id AND r.kind = 'calendar') THEN
            INSERT INTO ops.outbox (tenant_id, booking_id, kind, action) VALUES (p_tenant, b.id, 'calendar', 'upsert');
            v_fixed := v_fixed + 1;
        ELSIF NOT EXISTS (SELECT 1 FROM ops.incidents i
                          WHERE i.kind = 'calendar_drift' AND i.claim->>'ref' = b.ref AND i.status = 'open') THEN
            INSERT INTO ops.incidents (tenant_id, call_id, kind, summary, status, claim)
            VALUES (p_tenant, b.call_id, 'calendar_drift',
                    'Visit ' || b.ref || ' was ' || CASE v_what WHEN 'moved' THEN 'moved' ELSE 'removed' END
                    || ' in the calendar after it was confirmed. The customer has not been told.',
                    'open', jsonb_build_object('ref', b.ref, 'what', v_what, 'calendar_start', ev->>'start'));
            INSERT INTO ops.tasks (tenant_id, call_id, kind, summary, urgency, due_at)
            VALUES (p_tenant, b.call_id, 'calendar_changed',
                    'Visit ' || b.ref || ' (' || ops.say_window(b.during, t.timezone) || ') was '
                    || CASE v_what WHEN 'moved' THEN 'moved' ELSE 'removed' END
                    || ' in the calendar. Call the customer, then move or cancel the booking to match.',
                    'urgent', p_now + interval '15 minutes');
            v_incidents := v_incidents + 1;
        END IF;
    END LOOP;

    -- Events nobody booked through the front desk block that time for every crew.
    FOR ev IN SELECT e FROM jsonb_array_elements(v_cal) e
              WHERE coalesce(e->>'ref', '') = '' AND e->>'external_id' IS NOT NULL
    LOOP
        v_seen := v_seen || (ev->>'external_id');
        INSERT INTO ops.busy_blocks (tenant_id, crew_id, during, source, external_id)
        VALUES (p_tenant, NULL, tstzrange((ev->>'start')::timestamptz, (ev->>'end')::timestamptz), 'calendar', ev->>'external_id')
        ON CONFLICT (tenant_id, source, external_id) DO UPDATE SET during = EXCLUDED.during
        WHERE ops.busy_blocks.during <> EXCLUDED.during;
        IF FOUND THEN v_blocks := v_blocks + 1; END IF;
    END LOOP;
    DELETE FROM ops.busy_blocks
    WHERE tenant_id = p_tenant AND source = 'calendar' AND NOT (external_id = ANY (v_seen))
      AND lower(during) >= p_now AND lower(during) < p_now + interval '14 days';

    INSERT INTO ops.sync_log (tenant_id, job, ok, checked, fixed, detail, ended_at)
    VALUES (p_tenant, 'drift', true, v_checked, v_fixed,
            jsonb_build_object('incidents', v_incidents, 'blocks', v_blocks), now());
    RETURN jsonb_build_object('checked', v_checked, 'requeued', v_fixed, 'incidents', v_incidents, 'blocks', v_blocks);
END;
$$;

CREATE FUNCTION ops.drift_failed(p_tenant text, p_error text) RETURNS void
LANGUAGE sql AS $$
    INSERT INTO ops.sync_log (tenant_id, job, ok, detail, ended_at)
    VALUES (coalesce(p_tenant, '-'), 'drift', false, jsonb_build_object('error', left(coalesce(p_error, ''), 300)), now());
$$;

-- ------------------------------------------------------------------ W11 messages
-- One place every message goes through. Messages to customers are held: this is a demo, the
-- phone numbers are made up, and nothing is ever sent to them.
CREATE FUNCTION ops.notify(
    p_tenant text, p_call_id text, p_audience text, p_template text, p_body text, p_dedupe text,
    p_recipient text DEFAULT NULL)
RETURNS bigint LANGUAGE plpgsql AS $$
DECLARE
    v_id bigint;
BEGIN
    INSERT INTO ops.messages (tenant_id, call_id, channel, audience, recipient, template, body, status, dedupe_key)
    VALUES (p_tenant, p_call_id,
            CASE WHEN p_audience = 'owner' THEN 'telegram' ELSE 'sms' END, p_audience, p_recipient,
            p_template, p_body,
            CASE WHEN p_audience = 'owner' THEN 'queued' ELSE 'held_demo' END, p_dedupe)
    ON CONFLICT (dedupe_key) DO NOTHING
    RETURNING id INTO v_id;
    RETURN v_id;
END;
$$;

CREATE FUNCTION ops.call_summary_text(p_call_id text) RETURNS text
LANGUAGE sql STABLE AS $$
    SELECT t.name || ': call ended'
        || coalesce(' (' || (c.duration_ms / 60000) || 'm ' || lpad(((c.duration_ms % 60000) / 1000)::text, 2, '0') || 's', ' (')
        || coalesce(', ' || round(c.cost_cents, 1) || ' cents', '') || ')'
        || CASE WHEN c.fault IS NOT NULL THEN E'\nFault armed by the visitor: ' || replace(c.fault, '_', ' ') ELSE '' END
        || coalesce(E'\n' || (
               SELECT string_agg('- ' || cl.kind || coalesce(' ' || (cl.stated->>'ref'), '') || ': '
                                 || replace(last.verdict, '_', ' '), E'\n' ORDER BY cl.id)
               FROM ledger.claims cl
               CROSS JOIN LATERAL (SELECT v.verdict FROM ledger.verdicts v WHERE v.claim_id = cl.id
                                   ORDER BY v.id DESC LIMIT 1) last
               WHERE cl.call_id = c.call_id), E'\nNothing was promised on this call.')
    FROM ops.calls c JOIN ops.tenants t ON t.id = c.tenant_id
    WHERE c.call_id = p_call_id;
$$;

-- Queue what the owner should hear about: each checked call, and anything a person must do.
-- Scripted test calls are left out so a test run does not page anyone.
CREATE FUNCTION ops.queue_owner_messages() RETURNS int
LANGUAGE plpgsql AS $$
DECLARE
    n int := 0;
    r record;
BEGIN
    FOR r IN
        SELECT c.call_id, c.tenant_id FROM ops.calls c
        WHERE c.origin <> 'simulated' AND c.created_at > now() - interval '1 day'
          AND EXISTS (SELECT 1 FROM ledger.reconcile_runs x
                      WHERE x.call_id = c.call_id AND x.ended_at IS NOT NULL AND x.error IS NULL)
          AND NOT EXISTS (SELECT 1 FROM ops.messages m WHERE m.dedupe_key = 'summary:' || c.call_id)
    LOOP
        IF ops.notify(r.tenant_id, r.call_id, 'owner', 'call_summary',
                      ops.call_summary_text(r.call_id), 'summary:' || r.call_id) IS NOT NULL THEN
            n := n + 1;
        END IF;
    END LOOP;
    FOR r IN
        SELECT i.id, i.tenant_id, i.call_id, i.summary FROM ops.incidents i
        LEFT JOIN ops.calls c ON c.call_id = i.call_id
        WHERE i.status = 'open' AND i.opened_at > now() - interval '1 day'
          AND coalesce(c.origin, 'organic') <> 'simulated'
          AND NOT EXISTS (SELECT 1 FROM ops.messages m WHERE m.dedupe_key = 'incident:' || i.id)
    LOOP
        IF ops.notify(CASE WHEN r.tenant_id = '-' THEN (SELECT min(id) FROM ops.tenants) ELSE r.tenant_id END,
                      r.call_id, 'owner', 'needs_person', 'Needs a person: ' || r.summary, 'incident:' || r.id) IS NOT NULL THEN
            n := n + 1;
        END IF;
    END LOOP;
    RETURN n;
END;
$$;

-- Owner messages that are due, and where to send them. Nothing is returned until an owner
-- chat is connected, so messages wait instead of failing.
CREATE FUNCTION ops.messages_claim(p_limit int DEFAULT 10)
RETURNS TABLE (message_id bigint, chat_id text, body text)
LANGUAGE plpgsql AS $$
DECLARE
    v_chat text := (SELECT value FROM ops.settings WHERE key = 'owner_chat_id');
BEGIN
    IF v_chat IS NULL THEN
        RETURN;
    END IF;
    RETURN QUERY
    WITH due AS (
        SELECT m.id FROM ops.messages m
        WHERE m.status = 'queued' AND m.audience = 'owner' AND m.next_attempt_at <= now()
        ORDER BY m.id LIMIT p_limit
        FOR UPDATE SKIP LOCKED
    )
    UPDATE ops.messages m
    SET attempts = m.attempts + 1, next_attempt_at = now() + make_interval(secs => 60 * (m.attempts + 1))
    FROM due WHERE m.id = due.id
    RETURNING m.id, v_chat, m.body;
END;
$$;

CREATE FUNCTION ops.message_result(p_id bigint, p_ok boolean, p_error text) RETURNS text
LANGUAGE plpgsql AS $$
DECLARE
    v_status text;
BEGIN
    UPDATE ops.messages
    SET status = CASE WHEN coalesce(p_ok, false) THEN 'sent' WHEN attempts >= 3 THEN 'failed' ELSE 'queued' END,
        sent_at = CASE WHEN coalesce(p_ok, false) THEN now() END,
        error = CASE WHEN coalesce(p_ok, false) THEN NULL ELSE left(coalesce(p_error, 'not delivered'), 300) END
    WHERE id = p_id AND status = 'queued'
    RETURNING status INTO v_status;
    RETURN coalesce(v_status, 'unknown');
END;
$$;

-- ------------------------------------------------------------------ W6 follow-ups
-- A caller with a real job who did not end up booked gets a short sequence of nudges.
-- Returns the sequence and how long to wait before each step, or nothing to do.
CREATE FUNCTION ops.followup_start(p_call_id text) RETURNS jsonb
LANGUAGE plpgsql AS $$
DECLARE
    c ops.calls;
    t ops.tenants;
    v_id bigint;
    v_waits jsonb;
BEGIN
    SELECT * INTO c FROM ops.calls WHERE call_id = p_call_id;
    IF NOT FOUND OR c.extraction->>'real_job' IS DISTINCT FROM 'true'
       OR c.extraction->>'booking_stated' = 'true'
       OR EXISTS (SELECT 1 FROM ops.bookings b WHERE b.call_id = p_call_id AND b.status = 'confirmed') THEN
        RETURN jsonb_build_object('sequence_id', NULL, 'steps', '[]'::jsonb);
    END IF;
    SELECT * INTO t FROM ops.tenants WHERE id = c.tenant_id;
    -- seconds to wait before step 1, 2, 3. The demo uses minutes where a business would use days.
    v_waits := coalesce(t.config->'followup_wait_seconds', '[120, 180, 300]'::jsonb);
    INSERT INTO ops.sequences (tenant_id, call_id, kind) VALUES (c.tenant_id, p_call_id, 'unbooked_job')
    ON CONFLICT (call_id, kind) DO NOTHING
    RETURNING id INTO v_id;
    IF v_id IS NULL THEN
        RETURN jsonb_build_object('sequence_id', NULL, 'steps', '[]'::jsonb);
    END IF;
    RETURN jsonb_build_object('sequence_id', v_id, 'steps', (
        SELECT jsonb_agg(jsonb_build_object('sequence_id', v_id, 'step', w.n, 'wait_seconds', w.s::int) ORDER BY w.n)
        FROM jsonb_array_elements_text(v_waits) WITH ORDINALITY AS w(s, n)));
END;
$$;

-- Run one step. The stop conditions are checked here, at send time, not when the sequence
-- was planned: a caller who booked in the meantime must not get "still need a plumber?".
CREATE FUNCTION ops.followup_step(p_sequence_id bigint, p_step int) RETURNS jsonb
LANGUAGE plpgsql AS $$
DECLARE
    s ops.sequences;
    t ops.tenants;
    v_reason text;
    v_last int;
BEGIN
    SELECT * INTO s FROM ops.sequences WHERE id = p_sequence_id FOR UPDATE;
    IF NOT FOUND OR s.status <> 'active' THEN
        RETURN jsonb_build_object('stop', true, 'reason', coalesce(s.stop_reason, 'not active'));
    END IF;
    IF s.step >= p_step THEN
        RETURN jsonb_build_object('stop', false, 'reason', 'already sent');      -- a retried step sends nothing twice
    END IF;
    SELECT * INTO t FROM ops.tenants WHERE id = s.tenant_id;
    v_reason := CASE
        WHEN EXISTS (SELECT 1 FROM ops.bookings b WHERE b.call_id = s.call_id AND b.status = 'confirmed')
            THEN 'booked'
        WHEN EXISTS (SELECT 1 FROM ops.tasks k WHERE k.call_id = s.call_id AND k.done_at IS NOT NULL)
            THEN 'the office already called back'
        WHEN EXISTS (SELECT 1 FROM ops.customers c WHERE c.id = s.customer_id AND c.opted_out)
            THEN 'opted out' END;
    IF v_reason IS NOT NULL THEN
        UPDATE ops.sequences SET status = 'stopped', stop_reason = v_reason, updated_at = now() WHERE id = s.id;
        RETURN jsonb_build_object('stop', true, 'reason', v_reason);
    END IF;
    v_last := jsonb_array_length(coalesce(t.config->'followup_wait_seconds', '[120, 180, 300]'::jsonb));
    PERFORM ops.notify(s.tenant_id, s.call_id, 'customer', 'followup_' || p_step,
        CASE p_step
            WHEN 1 THEN 'Hi, this is ' || t.name || '. We could not get your visit booked on the phone. Reply with a day that suits you and we will sort it out.'
            WHEN 2 THEN t.name || ' here. Do you still need someone to come out? Reply YES and we will call you.'
            ELSE 'Last note from ' || t.name || ': we will close this request today. Call us any time if you still need help.' END,
        'seq:' || s.id || ':' || p_step);
    UPDATE ops.sequences
    SET step = p_step, status = CASE WHEN p_step >= v_last THEN 'finished' ELSE 'active' END, updated_at = now()
    WHERE id = s.id;
    RETURN jsonb_build_object('stop', p_step >= v_last, 'reason', CASE WHEN p_step >= v_last THEN 'finished' END);
END;
$$;

-- ------------------------------------------------------------------ W7 reminders and the daily digest
CREATE FUNCTION ops.queue_scheduled(p_now timestamptz DEFAULT now()) RETURNS jsonb
LANGUAGE plpgsql AS $$
DECLARE
    r record;
    v_reminders int := 0; v_digests int := 0;
    v_day date;
    v_body text;
BEGIN
    FOR r IN
        SELECT b.id, b.ref, b.tenant_id, b.call_id, b.during, t.timezone, t.name, c.phone_last2,
               CASE WHEN lower(b.during) <= p_now + interval '2 hours' THEN '2h' ELSE 'day' END AS kind
        FROM ops.bookings b
        JOIN ops.tenants t ON t.id = b.tenant_id
        JOIN ops.customers c ON c.id = b.customer_id
        WHERE b.status = 'confirmed' AND NOT c.opted_out
          AND lower(b.during) > p_now AND lower(b.during) <= p_now + interval '24 hours'
    LOOP
        IF ops.notify(r.tenant_id, r.call_id, 'customer', 'reminder_' || r.kind,
                      r.name || ': a reminder that your visit ' || r.ref || ' is '
                      || ops.say_window(r.during, r.timezone) || '. Reply C to cancel.',
                      'reminder:' || r.id || ':' || r.kind, 'phone ending ' || r.phone_last2) IS NOT NULL THEN
            v_reminders := v_reminders + 1;
        END IF;
    END LOOP;

    -- One digest per company per local day, from 7 am. Rebuilt from the tables, so a missed
    -- run sends when the next one comes round.
    FOR r IN SELECT * FROM ops.tenants LOOP
        v_day := (p_now AT TIME ZONE r.timezone)::date;
        CONTINUE WHEN extract(hour FROM p_now AT TIME ZONE r.timezone) < 7;
        v_body := r.name || ', ' || to_char(v_day, 'FMDay FMDD FMMonth') || E'\n'
            || 'Visits today: ' || (SELECT count(*) FROM ops.bookings b WHERE b.tenant_id = r.id AND b.status = 'confirmed'
                                    AND (lower(b.during) AT TIME ZONE r.timezone)::date = v_day) || E'\n'
            || 'Waiting for a person: ' || (SELECT count(*) FROM ops.tasks k WHERE k.tenant_id = r.id AND k.done_at IS NULL)
            || ' tasks, ' || (SELECT count(*) FROM ops.incidents i WHERE i.tenant_id = r.id AND i.status = 'open') || ' open incidents' || E'\n'
            || 'Yesterday: ' || (
                SELECT count(*) || ' calls, ' || coalesce(round(sum(c.cost_cents) / 100, 2), 0) || ' dollars'
                FROM ops.calls c WHERE c.tenant_id = r.id AND c.origin <> 'simulated'
                  AND (coalesce(c.started_at, c.created_at) AT TIME ZONE r.timezone)::date = v_day - 1) || E'\n'
            || 'Promises yesterday: ' || coalesce((
                SELECT string_agg(x.n || ' ' || replace(x.verdict, '_', ' '), ', ' ORDER BY x.verdict)
                FROM (SELECT v.verdict, count(*) AS n
                      FROM ledger.verdicts v JOIN ops.calls c ON c.call_id = v.call_id
                      WHERE c.tenant_id = r.id AND c.origin <> 'simulated'
                        AND (coalesce(c.started_at, c.created_at) AT TIME ZONE r.timezone)::date = v_day - 1
                      GROUP BY v.verdict) x), 'none');
        IF ops.notify(r.id, NULL, 'owner', 'daily_digest', v_body, 'digest:' || r.id || ':' || v_day) IS NOT NULL THEN
            v_digests := v_digests + 1;
        END IF;
    END LOOP;
    RETURN jsonb_build_object('reminders', v_reminders, 'digests', v_digests);
END;
$$;

-- ------------------------------------------------------------------ W8 leads who ask for a call
-- The form offers a fixed list, so nothing a visitor types ever reaches the agent's prompt.
CREATE FUNCTION ops.lead_create(p_tenant text, p_issue text, p_consent boolean, p_consent_text text)
RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE
    t ops.tenants;
    v_token text;
BEGIN
    SELECT * INTO t FROM ops.tenants WHERE id = p_tenant;
    IF NOT FOUND THEN
        RETURN jsonb_build_object('ok', false, 'code', 'UNKNOWN_COMPANY', 'message', 'That company does not exist.');
    ELSIF p_consent IS NOT TRUE OR coalesce(trim(p_consent_text), '') = '' THEN
        RETURN jsonb_build_object('ok', false, 'code', 'NO_CONSENT', 'message', 'Tick the box to say we may call you.');
    ELSIF NOT (t.config->'services') ? coalesce(p_issue, '') THEN
        RETURN jsonb_build_object('ok', false, 'code', 'UNKNOWN_ISSUE', 'message', 'Pick one of the listed reasons.');
    ELSIF (SELECT count(*) FROM ops.leads WHERE tenant_id = p_tenant AND created_at >= date_trunc('day', now()))
          >= coalesce((t.config#>>'{limits,calls_per_day}')::int, 60) THEN
        RETURN jsonb_build_object('ok', false, 'code', 'DAILY_LIMIT', 'message', 'The demo has had its calls for today.');
    END IF;
    INSERT INTO ops.leads (tenant_id, issue, consent_text, consent_at)
    VALUES (p_tenant, p_issue, left(p_consent_text, 300), now())
    RETURNING token INTO v_token;
    RETURN jsonb_build_object('ok', true, 'lead', v_token, 'issue', p_issue);
END;
$$;

-- W4 calls this instead of call_event directly. Same result, plus two things that hang off
-- an event: the lead whose call-back this was, and whether a follow-up should start.
CREATE FUNCTION ops.on_call_event(p_body jsonb) RETURNS jsonb
LANGUAGE plpgsql AS $$
DECLARE
    r jsonb := ops.call_event(p_body);
    v_lead text := p_body#>>'{call,metadata,lead}';
    v_call text := p_body#>>'{call,call_id}';
BEGIN
    IF (r->>'stored')::boolean AND v_lead IS NOT NULL AND p_body#>>'{call,start_timestamp}' ~ '^[0-9]+$' THEN
        UPDATE ops.leads
        SET call_id = v_call,
            ring_ms = greatest(0, (extract(epoch FROM to_timestamp((p_body#>>'{call,start_timestamp}')::numeric / 1000)
                                                   - created_at) * 1000)::int)
        WHERE token = v_lead AND call_id IS NULL;
    END IF;
    RETURN r || jsonb_build_object(
        'call_id', v_call,
        'start_followup', (r->>'stored')::boolean AND p_body->>'event' = 'call_analyzed');
END;
$$;
