-- A caller can ask to be called back at a time that suits them. The agent asks when, and
-- `request_callback` saves a task for the office at that time. If the caller gives no time,
-- or hangs up before saying one, the call-back is set for the company's default delay
-- (`callback_default_minutes`), moved to the next opening time when the office is closed.
-- The demo dials no one: the task is what a person, or a later dialler, would act on.

-- "Wednesday, December 23rd, at 4:15 pm"
CREATE FUNCTION ops.say_moment(p_at timestamptz, p_tz text) RETURNS text
LANGUAGE sql STABLE AS $$
    SELECT to_char(l, 'FMDay, FMMonth FMDDth') || ', at ' || ops.say_clock(l, true)
    FROM (SELECT p_at AT TIME ZONE p_tz AS l) x;
$$;

-- The first moment at or after p_at when the office is open, within two weeks. NULL if none.
CREATE FUNCTION ops.next_open_moment(p_tenant text, p_at timestamptz) RETURNS timestamptz
LANGUAGE plpgsql STABLE AS $$
DECLARE
    v_day date := (SELECT (p_at AT TIME ZONE t.timezone)::date FROM ops.tenants t WHERE t.id = p_tenant);
BEGIN
    IF EXISTS (SELECT 1 FROM ops.windows(p_tenant, v_day, v_day) w
               WHERE p_at >= w.slot_start AND p_at < w.slot_end) THEN
        RETURN p_at;
    END IF;
    RETURN (SELECT min(w.slot_start) FROM ops.windows(p_tenant, v_day, v_day + 14) w WHERE w.slot_start > p_at);
END;
$$;

-- When a call-back is due if nobody said when: the default delay, then the next opening time.
CREATE FUNCTION ops.callback_default_at(p_tenant text, p_now timestamptz DEFAULT now()) RETURNS timestamptz
LANGUAGE sql STABLE AS $$
    SELECT coalesce(ops.next_open_moment(p_tenant, p_now + make_interval(mins => m)),
                    p_now + make_interval(mins => m))
    FROM (SELECT coalesce((config->>'callback_default_minutes')::int, 30) AS m
          FROM ops.tenants WHERE id = p_tenant) x;
$$;

-- p_when: the local time the caller asked for, "YYYY-MM-DD HH:MM". Empty means "no time given".
-- One call-back per call: asking again on the same call moves it, so a retry changes nothing.
CREATE FUNCTION ops.request_callback(
    p_tenant text, p_call_id text, p_when text, p_summary text, p_now timestamptz DEFAULT now())
RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE
    t ops.tenants := ops.require_tenant(p_tenant);
    v_text text := nullif(trim(coalesce(p_when, '')), '');
    v_at timestamptz;
    v_asked boolean := v_text IS NOT NULL;
    v_id bigint;
    v_summary text;
BEGIN
    IF coalesce(p_call_id, '') = '' THEN
        RAISE EXCEPTION 'call_id is required' USING ERRCODE = '22023';
    END IF;
    IF v_asked THEN
        IF v_text !~ '^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}' THEN
            RETURN ops.result(false, 'BAD_TIME', 'Sorry, what day and time would suit you for the call?');
        END IF;
        BEGIN
            v_at := (replace(left(v_text, 16), 'T', ' ')::timestamp) AT TIME ZONE t.timezone;
        EXCEPTION WHEN OTHERS THEN
            RETURN ops.result(false, 'BAD_TIME', 'Sorry, what day and time would suit you for the call?');
        END;
        IF v_at < p_now THEN
            RETURN ops.result(false, 'TIME_PASSED', 'That time has already passed. What time would suit you?');
        ELSIF v_at > p_now + interval '14 days' THEN
            RETURN ops.result(false, 'TOO_FAR', 'I can set a call-back up to two weeks ahead. What time would suit you?');
        ELSIF ops.next_open_moment(p_tenant, v_at) IS DISTINCT FROM v_at THEN
            RETURN ops.result(false, 'OFFICE_CLOSED',
                'The office is closed then. It''s open ' || coalesce(t.config#>>'{agent_vars,hours_summary}', 'during business hours')
                || '. What time in those hours suits you?',
                jsonb_build_object('next_open', ops.next_open_moment(p_tenant, v_at)));
        END IF;
    ELSE
        v_at := ops.callback_default_at(p_tenant, p_now);
    END IF;

    v_summary := coalesce(nullif(trim(p_summary), ''), 'The caller asked to be called back.')
        || CASE WHEN v_asked THEN ' The caller asked for ' ELSE ' No time was given, so it is set for ' END
        || ops.say_moment(v_at, t.timezone) || '.';
    PERFORM pg_advisory_xact_lock(hashtext('callback:' || p_call_id));
    UPDATE ops.tasks SET due_at = v_at, summary = v_summary
    WHERE call_id = p_call_id AND kind = 'callback_request' AND done_at IS NULL
    RETURNING id INTO v_id;
    IF v_id IS NULL THEN
        INSERT INTO ops.tasks (tenant_id, call_id, kind, summary, urgency, due_at)
        VALUES (p_tenant, p_call_id, 'callback_request', v_summary, 'normal', v_at)
        RETURNING id INTO v_id;
    END IF;
    RETURN ops.result(true, 'CALLBACK_SET',
        CASE WHEN v_asked THEN 'Got it. Someone from the office will call you back on '
             ELSE 'No problem. Someone from the office will call you back on ' END
        || ops.say_moment(v_at, t.timezone) || '.',
        jsonb_build_object('task_id', v_id, 'due_at', v_at, 'time_given', v_asked));
END;
$$;

-- The tools dispatcher from 006, with request_callback added. Nothing else changes.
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
        WHEN 'request_callback'   THEN ARRAY['summary']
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
                    WHEN 'request_callback'   THEN ops.request_callback(v_tenant, v_call_id, a->>'when', a->>'summary', p_now)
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

-- The repair function from 006. Only the call-back branch changes: it uses the default delay.
CREATE OR REPLACE FUNCTION ops.repair(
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
        -- Nothing was saved on the call. The call-back is set for the company's default delay.
        INSERT INTO ops.tasks (tenant_id, call_id, kind, summary, urgency, due_at)
        VALUES (k.tenant_id, p_call_id,
                CASE WHEN s->>'requested' = 'true' THEN 'callback_request' ELSE 'message' END,
                CASE WHEN s->>'requested' = 'true'
                     THEN 'The caller asked to be called back' || coalesce(' (' || nullif(s->>'window_text', '') || ')', '')
                          || ' and the call ended before a time was saved. Call them back.'
                     ELSE 'The caller was promised a call-back on this call, and no message was taken. Call them back.' END,
                'normal', ops.callback_default_at(k.tenant_id));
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

-- The follow-up step from 007. A caller who asked to be called back gets no texts as well.
CREATE OR REPLACE FUNCTION ops.followup_step(p_sequence_id bigint, p_step int) RETURNS jsonb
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
        WHEN EXISTS (SELECT 1 FROM ops.tasks k WHERE k.call_id = s.call_id AND k.kind = 'callback_request')
            THEN 'the caller asked to be called back instead'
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
