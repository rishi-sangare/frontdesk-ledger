-- Call events from Retell, the faults a visitor can arm, and the repairs that follow a
-- verdict from the checker.

ALTER TABLE ops.tool_calls ADD COLUMN facts jsonb;
ALTER TABLE ops.calls      ADD COLUMN fault text;
ALTER TABLE ops.bookings   ADD COLUMN fault text;
ALTER TABLE ops.incidents  ADD COLUMN verdict_id bigint UNIQUE,
                           ADD COLUMN outcome text,
                           ADD COLUMN claim jsonb;

-- Put a booking in a window on whichever crew is free, the crew it already has first.
-- The exclusion constraint decides. Returns false if no crew can take it.
CREATE FUNCTION ops.place_booking(p_id bigint, p_during tstzrange) RETURNS boolean
LANGUAGE plpgsql AS $$
DECLARE
    b ops.bookings;
    v_crew text;
BEGIN
    SELECT * INTO b FROM ops.bookings WHERE id = p_id;
    IF NOT FOUND OR p_during IS NULL OR isempty(p_during) THEN
        RETURN false;
    END IF;
    FOR v_crew IN
        SELECT c.id FROM ops.crews c
        WHERE c.tenant_id = b.tenant_id AND c.active
          AND NOT EXISTS (
              SELECT 1 FROM ops.busy_blocks k
              WHERE k.tenant_id = b.tenant_id AND (k.crew_id IS NULL OR k.crew_id = c.id) AND k.during && p_during)
        ORDER BY (c.id = b.crew_id) DESC, c.id
    LOOP
        BEGIN
            UPDATE ops.bookings
            SET during = p_during, crew_id = v_crew, status = 'confirmed', cancelled_at = NULL, updated_at = now()
            WHERE id = p_id;
            RETURN true;
        EXCEPTION WHEN exclusion_violation THEN
            NULL;
        END;
    END LOOP;
    RETURN false;
END;
$$;

-- ------------------------------------------------------------------ dispatcher, now with faults
-- Replaces the version in 005. The only additions are the fault lines and the facts column.
CREATE OR REPLACE FUNCTION ops.tool_dispatch(
    p_call jsonb, p_tool text, p_args jsonb, p_now timestamptz DEFAULT now())
RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE
    v_started  timestamptz := clock_timestamp();
    v_call_id  text := nullif(p_call->>'call_id', '');
    -- The tenant comes from the signed call object, never from an argument the model fills in.
    v_tenant   text := coalesce(nullif(p_call#>>'{metadata,tenant}', ''),
                                nullif(p_call#>>'{retell_llm_dynamic_variables,tenant_id}', ''));
    v_build    text := nullif(p_call#>>'{retell_llm_dynamic_variables,build_hash}', '');
    v_origin   text := p_call#>>'{metadata,origin}';
    a          jsonb := coalesce(p_args, '{}'::jsonb);
    v_required text[];
    v_missing  text[];
    v_err      text;
    v_fault    text;
    v_booking  bigint;
    v_slot     record;
    v_facts    jsonb;
    r          jsonb;
BEGIN
    IF jsonb_typeof(a) IS DISTINCT FROM 'object' THEN
        a := '{}'::jsonb;
    END IF;

    IF v_call_id IS NULL OR v_tenant IS NULL
       OR NOT EXISTS (SELECT 1 FROM ops.tenants WHERE id = v_tenant) THEN
        INSERT INTO ops.security_events (kind, detail)
        VALUES ('tool_call_without_context',
                jsonb_build_object('tool', p_tool, 'call_id', v_call_id, 'tenant', v_tenant));
        RETURN ops.result(false, 'BAD_CALL', ops.sorry_line());
    END IF;

    -- A fault is only ever applied when the tenant allows it and the call itself carries it
    -- in its signed metadata. It was put there by the visitor who started that call.
    v_fault := p_call#>>'{metadata,fault}';
    IF v_fault NOT IN ('lost_booking', 'wrong_time', 'lost_reply', 'tool_down', 'slow_tool')
       OR NOT (SELECT chaos FROM ops.tenants WHERE id = v_tenant) THEN
        v_fault := NULL;
    END IF;

    -- First tool call of a call creates its row. The events workflow fills in the rest later.
    INSERT INTO ops.calls (call_id, tenant_id, channel, origin, started_at, build_hash, fault)
    VALUES (v_call_id, v_tenant,
            CASE WHEN p_call->>'call_type' = 'phone_call' THEN 'phone' ELSE 'web' END,
            CASE WHEN v_fault IS NOT NULL AND v_origin IS DISTINCT FROM 'simulated' THEN 'injected'
                 WHEN v_origin IN ('injected', 'simulated') THEN v_origin ELSE 'organic' END,
            CASE WHEN p_call->>'start_timestamp' ~ '^[0-9]+$'
                 THEN to_timestamp((p_call->>'start_timestamp')::numeric / 1000) END,
            v_build, v_fault)
    ON CONFLICT (call_id) DO NOTHING;

    v_required := CASE p_tool
        WHEN 'check_service_area' THEN ARRAY['zip']
        WHEN 'get_open_slots'     THEN ARRAY[]::text[]
        WHEN 'book_visit'         THEN ARRAY['slot_id', 'name']
        WHEN 'find_booking'       THEN ARRAY['phone']
        WHEN 'reschedule_visit'   THEN ARRAY['ref', 'phone', 'slot_id']
        WHEN 'cancel_visit'       THEN ARRAY['ref', 'phone']
        WHEN 'page_on_call'       THEN ARRAY['summary']
        WHEN 'take_message'       THEN ARRAY['summary']
    END;

    IF v_required IS NULL THEN
        r := ops.result(false, 'UNKNOWN_TOOL', ops.sorry_line());
    ELSE
        SELECT array_agg(k ORDER BY ord) INTO v_missing
        FROM unnest(v_required) WITH ORDINALITY AS u(k, ord)
        WHERE coalesce(trim(a->>k), '') = '';

        IF v_missing IS NOT NULL THEN
            r := ops.result(false, 'MISSING_ARGUMENT',
                'I still need ' || CASE v_missing[1]
                    WHEN 'zip'     THEN 'the ZIP code'
                    WHEN 'slot_id' THEN 'the time you''d like'
                    WHEN 'name'    THEN 'your name'
                    WHEN 'phone'   THEN 'the phone number'
                    WHEN 'ref'     THEN 'the booking reference'
                    ELSE 'a short description of what you need' END || '.',
                jsonb_build_object('missing', to_jsonb(v_missing)));
        ELSE
            BEGIN
                IF p_tool = 'book_visit' AND v_fault = 'tool_down' THEN
                    RAISE EXCEPTION 'injected fault: the booking tool is down';
                ELSIF p_tool = 'book_visit' AND v_fault = 'slow_tool' THEN
                    PERFORM pg_sleep(4);
                END IF;
                r := CASE p_tool
                    WHEN 'check_service_area' THEN ops.check_service_area(v_tenant, a->>'zip')
                    WHEN 'get_open_slots'     THEN ops.get_open_slots(v_tenant, nullif(trim(a->>'day_hint'), ''), 3, p_now)
                    WHEN 'book_visit'         THEN ops.book_visit(
                        v_tenant, v_call_id, a->>'slot_id', a->>'name', a->>'phone', a->>'address',
                        a->>'zip', a->>'issue', coalesce(nullif(trim(a->>'job_type'), ''), 'general'),
                        v_build, p_now)
                    WHEN 'find_booking'       THEN ops.find_booking(v_tenant, a->>'phone', p_now)
                    WHEN 'reschedule_visit'   THEN ops.reschedule_visit(
                        v_tenant, v_call_id, a->>'ref', a->>'phone', a->>'slot_id', p_now)
                    WHEN 'cancel_visit'       THEN ops.cancel_visit(v_tenant, v_call_id, a->>'ref', a->>'phone')
                    WHEN 'page_on_call'       THEN ops.create_callback(v_tenant, v_call_id, 'page', a->>'summary', 'urgent')
                    WHEN 'take_message'       THEN ops.create_callback(v_tenant, v_call_id, 'message', a->>'summary', 'normal')
                END;
            EXCEPTION WHEN OTHERS THEN
                -- Whatever the tool had started is rolled back. The caller is told plainly, and
                -- a person gets a task so the call is not lost.
                GET STACKED DIAGNOSTICS v_err = MESSAGE_TEXT;
                r := ops.result(false, 'ERROR', ops.sorry_line());
                INSERT INTO ops.tasks (tenant_id, call_id, kind, summary, urgency, due_at)
                VALUES (v_tenant, v_call_id, 'tool_error',
                        'The ' || p_tool || ' tool failed during a call: ' || left(v_err, 300),
                        'normal', now() + interval '2 hours');
            END;
        END IF;
    END IF;

    -- The three faults that make what was said differ from what exists. Each happens after
    -- the tool has answered honestly, the way a real downstream failure would.
    v_facts := r->'facts';
    IF p_tool = 'book_visit' AND r->>'code' = 'BOOKED' AND v_fault IN ('lost_booking', 'wrong_time', 'lost_reply') THEN
        v_booking := (r#>>'{facts,booking_id}')::bigint;
        IF v_fault = 'lost_booking' THEN
            -- The caller hears "you're booked". The booking does not survive.
            UPDATE ops.bookings SET status = 'cancelled', cancelled_at = now(), fault = v_fault, updated_at = now()
            WHERE id = v_booking;
        ELSIF v_fault = 'wrong_time' THEN
            -- The caller hears one window. The booking ends up in a later one.
            FOR v_slot IN
                SELECT o.slot_start, o.slot_end
                FROM ops.open_slots(v_tenant, (r#>>'{facts,end}')::timestamptz,
                                    (r#>>'{facts,end}')::timestamptz + interval '7 days') o
                ORDER BY o.slot_start LIMIT 6
            LOOP
                EXIT WHEN ops.place_booking(v_booking, tstzrange(v_slot.slot_start, v_slot.slot_end));
            END LOOP;
            UPDATE ops.bookings SET fault = v_fault WHERE id = v_booking;
        ELSE
            -- The booking is stored. The answer never reaches the agent.
            UPDATE ops.bookings SET fault = v_fault WHERE id = v_booking;
            r := ops.result(false, 'ERROR', ops.sorry_line());
            v_facts := NULL;
        END IF;
    END IF;

    INSERT INTO ops.tool_calls (call_id, tenant_id, tool, args_hash, result_code, ok, say, ms, facts)
    VALUES (v_call_id, v_tenant, left(coalesce(p_tool, '(none)'), 60),
            encode(sha256(convert_to(a::text, 'UTF8')), 'hex'),
            r->>'code', (r->>'ok')::boolean, r->>'say',
            (extract(epoch FROM clock_timestamp() - v_started) * 1000)::int, v_facts);
    RETURN r;
END;
$$;

-- ------------------------------------------------------------------ call events
-- One Retell webhook event in, one row stored, the call row kept up to date.
-- Returns { stored, duplicate }. The transcript and recording links are dropped before storing:
-- the checker works from tool answers and extracted fields, so nothing a caller said is kept here.
CREATE FUNCTION ops.call_event(p_body jsonb) RETURNS jsonb
LANGUAGE plpgsql AS $$
DECLARE
    v_event   text := p_body->>'event';
    c         jsonb := coalesce(p_body->'call', '{}'::jsonb);
    v_call_id text := nullif(c->>'call_id', '');
    v_tenant  text := coalesce(nullif(c#>>'{metadata,tenant}', ''),
                               nullif(c#>>'{retell_llm_dynamic_variables,tenant_id}', ''));
    v_origin  text := c#>>'{metadata,origin}';
    v_fault   text := c#>>'{metadata,fault}';
    n         int;
BEGIN
    IF v_event IS NULL OR v_call_id IS NULL OR v_tenant IS NULL
       OR NOT EXISTS (SELECT 1 FROM ops.tenants WHERE id = v_tenant) THEN
        INSERT INTO ops.security_events (kind, detail)
        VALUES ('event_without_context', jsonb_build_object('event', v_event, 'call_id', v_call_id, 'tenant', v_tenant));
        RETURN jsonb_build_object('stored', false, 'duplicate', false);
    END IF;

    INSERT INTO ops.call_events (call_id, event, payload)
    VALUES (v_call_id, left(v_event, 60),
            c - 'transcript' - 'transcript_object' - 'transcript_with_tool_calls' - 'scrubbed_transcript_with_tool_calls'
              - 'access_token' - 'recording_url' - 'recording_multi_channel_url' - 'scrubbed_recording_url'
              - 'scrubbed_recording_multi_channel_url' - 'public_log_url' - 'knowledge_base_retrieved_contents_url')
    ON CONFLICT (event, call_id) DO NOTHING;
    GET DIAGNOSTICS n = ROW_COUNT;
    IF n = 0 THEN
        RETURN jsonb_build_object('stored', false, 'duplicate', true);
    END IF;

    INSERT INTO ops.calls (call_id, tenant_id, channel, origin, fault, build_hash)
    VALUES (v_call_id, v_tenant,
            CASE WHEN c->>'call_type' = 'phone_call' THEN 'phone' ELSE 'web' END,
            CASE WHEN v_origin IN ('injected', 'simulated') THEN v_origin ELSE 'organic' END,
            NULL, nullif(c#>>'{retell_llm_dynamic_variables,build_hash}', ''))
    ON CONFLICT (call_id) DO NOTHING;

    UPDATE ops.calls SET
        started_at = coalesce(CASE WHEN c->>'start_timestamp' ~ '^[0-9]+$'
                                   THEN to_timestamp((c->>'start_timestamp')::numeric / 1000) END, started_at),
        ended_at = coalesce(CASE WHEN c->>'end_timestamp' ~ '^[0-9]+$'
                                 THEN to_timestamp((c->>'end_timestamp')::numeric / 1000) END, ended_at),
        duration_ms = coalesce(CASE WHEN c->>'duration_ms' ~ '^[0-9]+$' THEN (c->>'duration_ms')::int END, duration_ms),
        disconnection_reason = coalesce(nullif(c->>'disconnection_reason', ''), disconnection_reason),
        cost_cents = coalesce(CASE WHEN c#>>'{call_cost,combined_cost}' ~ '^[0-9.]+$'
                                   THEN (c#>>'{call_cost,combined_cost}')::numeric END, cost_cents),
        latency = coalesce(nullif(c->'latency', 'null'::jsonb), latency),
        extraction = CASE WHEN v_event = 'call_analyzed'
                          THEN coalesce(c#>'{call_analysis,custom_analysis_data}', '{}'::jsonb)
                               || jsonb_build_object('user_sentiment', c#>'{call_analysis,user_sentiment}',
                                                     'call_successful', c#>'{call_analysis,call_successful}')
                          ELSE extraction END
    WHERE call_id = v_call_id;

    RETURN jsonb_build_object('stored', true, 'duplicate', false);
END;
$$;

-- ------------------------------------------------------------------ repair
CREATE FUNCTION ops.incident_step(p_incident bigint, p_step text, p_detail jsonb DEFAULT '{}'::jsonb)
RETURNS void LANGUAGE sql AS $$
    INSERT INTO ops.incident_events (incident_id, step, detail) VALUES (p_incident, p_step, p_detail);
$$;

-- Called by the repair workflow for each verdict that says a promise was not kept.
-- Safe to call twice: the verdict id is unique on incidents, and the second call returns
-- what the first one did.
CREATE FUNCTION ops.repair(
    p_verdict_id bigint, p_call_id text, p_kind text, p_verdict text, p_field text, p_stated jsonb)
RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE
    k         ops.calls;
    t         ops.tenants;
    b         ops.bookings;
    s         jsonb := coalesce(p_stated, '{}'::jsonb);
    v_id      bigint;
    v_ref     text := ops.norm_ref(s->>'ref');
    v_window  tstzrange;
    v_when    text;
    v_outcome text;
    v_status  text := 'repaired';
    v_summary text;
BEGIN
    SELECT * INTO k FROM ops.calls WHERE call_id = p_call_id;
    IF NOT FOUND THEN
        RETURN jsonb_build_object('error', 'unknown call');
    END IF;
    SELECT * INTO t FROM ops.tenants WHERE id = k.tenant_id;

    v_summary := CASE
        WHEN p_verdict = 'broken' AND p_kind = 'booked' THEN 'The caller was told a visit was booked. No confirmed booking exists.'
        WHEN p_verdict = 'mismatch' THEN 'The booking differs from what the caller was told (' || coalesce(p_field, 'details') || ').'
        WHEN p_verdict = 'unreported_action' THEN 'A visit was booked, but the caller was told it could not be confirmed.'
        WHEN p_verdict = 'broken' AND p_kind = 'callback' THEN 'The caller was promised a call-back. No task exists for it.'
        WHEN p_verdict = 'broken' AND p_kind = 'cancelled' THEN 'The caller was told a visit was cancelled. It is still confirmed.'
        ELSE 'A promise made on a call was not kept (' || p_kind || ').' END;

    INSERT INTO ops.incidents (tenant_id, call_id, kind, summary, injected, verdict_id, claim)
    VALUES (k.tenant_id, p_call_id, p_verdict || ':' || p_kind, v_summary, k.origin = 'injected', p_verdict_id, s)
    ON CONFLICT (verdict_id) DO NOTHING
    RETURNING id INTO v_id;
    IF v_id IS NULL THEN
        RETURN (SELECT jsonb_build_object('incident_id', i.id, 'status', i.status, 'outcome', i.outcome, 'repeat', true)
                FROM ops.incidents i WHERE i.verdict_id = p_verdict_id);
    END IF;
    PERFORM ops.incident_step(v_id, 'detected', jsonb_build_object('verdict', p_verdict, 'kind', p_kind, 'field', p_field));

    IF v_ref IS NOT NULL THEN
        SELECT * INTO b FROM ops.bookings WHERE tenant_id = k.tenant_id AND ref = v_ref;
    END IF;
    IF b.id IS NULL AND p_kind IN ('booked', 'rescheduled') THEN
        SELECT * INTO b FROM ops.bookings WHERE tenant_id = k.tenant_id AND call_id = p_call_id
        ORDER BY id DESC LIMIT 1;
    END IF;
    IF s->>'start' IS NOT NULL AND s->>'end' IS NOT NULL THEN
        v_window := tstzrange((s->>'start')::timestamptz, (s->>'end')::timestamptz);
    ELSIF b.id IS NOT NULL THEN
        v_window := b.during;
    END IF;
    v_when := CASE WHEN v_window IS NOT NULL THEN ops.say_window(v_window, t.timezone) END;

    IF p_kind IN ('booked', 'rescheduled') AND p_verdict IN ('broken', 'mismatch') THEN
        IF b.id IS NOT NULL AND v_window IS NOT NULL AND ops.place_booking(b.id, v_window) THEN
            PERFORM ops.queue_mirror(k.tenant_id, b.id, 'upsert');
            SELECT * INTO b FROM ops.bookings WHERE id = b.id;      -- read it back
            v_outcome := CASE WHEN p_verdict = 'broken' THEN 'rebooked' ELSE 'moved_back' END;
            PERFORM ops.incident_step(v_id, v_outcome, jsonb_build_object(
                'ref', b.ref, 'crew', b.crew_id, 'window', ops.say_window(b.during, t.timezone)));
            PERFORM ops.incident_step(v_id, 'read_back', jsonb_build_object('status', b.status, 'start', lower(b.during)));
        ELSE
            -- The time the caller was promised is gone, or there is nothing to restore.
            INSERT INTO ops.tasks (tenant_id, call_id, kind, summary, urgency, due_at)
            VALUES (k.tenant_id, p_call_id, 'broken_promise',
                    'A caller was told they were booked' || coalesce(' for ' || v_when, '')
                    || coalesce(' (ref ' || b.ref || ')', '') || ' but that visit could not be restored. Call them back.',
                    'urgent', now() + interval '15 minutes');
            v_outcome := 'needs_person';
            v_status := 'open';
            PERFORM ops.incident_step(v_id, 'urgent_task_created', jsonb_build_object('reason',
                CASE WHEN b.id IS NULL THEN 'no booking to restore' ELSE 'the window is no longer free' END));
        END IF;

    ELSIF p_verdict = 'unreported_action' THEN
        INSERT INTO ops.tasks (tenant_id, call_id, kind, summary, urgency, due_at)
        VALUES (k.tenant_id, p_call_id, 'confirm_with_customer',
                'Visit ' || coalesce(b.ref, '(unknown)') || coalesce(' on ' || v_when, '')
                || ' was booked, but the caller was told it could not be confirmed. Call to confirm or cancel.',
                'normal', now() + interval '2 hours');
        v_outcome := 'handed_to_person';
        v_status := 'closed';
        PERFORM ops.incident_step(v_id, 'task_created', jsonb_build_object('ref', b.ref));

    ELSIF p_kind = 'callback' AND p_verdict = 'broken' THEN
        INSERT INTO ops.tasks (tenant_id, call_id, kind, summary, urgency, due_at)
        VALUES (k.tenant_id, p_call_id, 'message',
                'The caller was promised a call-back on this call, and no message was taken. Call them back.',
                'normal', now() + interval '2 hours');
        v_outcome := 'task_created';
        PERFORM ops.incident_step(v_id, 'task_created', '{}'::jsonb);

    ELSIF p_kind = 'cancelled' AND p_verdict = 'broken' AND b.id IS NOT NULL THEN
        UPDATE ops.bookings SET status = 'cancelled', cancelled_at = now(), updated_at = now() WHERE id = b.id;
        PERFORM ops.queue_mirror(k.tenant_id, b.id, 'delete');
        v_outcome := 'cancelled_now';
        PERFORM ops.incident_step(v_id, 'cancelled_now', jsonb_build_object('ref', b.ref));

    ELSE
        INSERT INTO ops.tasks (tenant_id, call_id, kind, summary, urgency, due_at)
        VALUES (k.tenant_id, p_call_id, 'review_call', v_summary || ' Listen to the call and follow up.',
                'normal', now() + interval '2 hours');
        v_outcome := 'handed_to_person';
        v_status := 'closed';
        PERFORM ops.incident_step(v_id, 'task_created', '{}'::jsonb);
    END IF;

    UPDATE ops.incidents
    SET status = v_status, outcome = v_outcome, closed_at = CASE WHEN v_status = 'open' THEN NULL ELSE now() END
    WHERE id = v_id;
    RETURN jsonb_build_object('incident_id', v_id, 'status', v_status, 'outcome', v_outcome, 'repeat', false);
END;
$$;

-- A workflow that fails in n8n lands here through the error workflow. No payloads, no secrets.
CREATE FUNCTION ops.workflow_error(p_workflow text, p_node text, p_message text, p_execution text)
RETURNS bigint LANGUAGE plpgsql AS $$
DECLARE
    v_id bigint;
BEGIN
    INSERT INTO ops.incidents (tenant_id, kind, summary, status)
    VALUES ('-', 'workflow_error',
            'Workflow "' || coalesce(p_workflow, '?') || '" failed at "' || coalesce(p_node, '?') || '".', 'open')
    RETURNING id INTO v_id;
    PERFORM ops.incident_step(v_id, 'error', jsonb_build_object(
        'message', left(coalesce(p_message, ''), 300), 'execution', p_execution));
    RETURN v_id;
END;
$$;

-- Which verdicts still need the repair workflow. The checker owns ledger.verdicts; n8n reads it.
CREATE VIEW ops.repair_queue AS
SELECT v.id AS verdict_id, v.call_id, c.kind, v.verdict, v.field, c.stated
FROM ledger.verdicts v
JOIN ledger.claims c ON c.id = v.claim_id
WHERE v.verdict IN ('broken', 'mismatch', 'unreported_action')
  AND NOT EXISTS (SELECT 1 FROM ops.incidents i WHERE i.verdict_id = v.id)
ORDER BY v.id;
