-- Call-backs the caller asks for are made by the AI agent, which answers around the clock, so
-- any time the caller names is accepted, and the default (no time given, or a hang-up) is simply
-- `callback_default_minutes` later. Tasks for a person keep to opening hours (callback_default_at).

-- When the AI calls back if nobody said when: the default delay, at any hour.
CREATE FUNCTION ops.ai_callback_default_at(p_tenant text, p_now timestamptz DEFAULT now()) RETURNS timestamptz
LANGUAGE sql STABLE AS $$
    SELECT p_now + make_interval(mins => coalesce((config->>'callback_default_minutes')::int, 30))
    FROM ops.tenants WHERE id = p_tenant;
$$;

CREATE OR REPLACE FUNCTION ops.request_callback(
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
        END IF;
    ELSE
        v_at := ops.ai_callback_default_at(p_tenant, p_now);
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
        CASE WHEN v_asked THEN 'Got it. We''ll call you back on '
             ELSE 'No problem. We''ll call you back on ' END
        || ops.say_moment(v_at, t.timezone) || '.',
        jsonb_build_object('task_id', v_id, 'due_at', v_at, 'time_given', v_asked));
END;
$$;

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
                'normal', CASE WHEN s->>'requested' = 'true' THEN ops.ai_callback_default_at(k.tenant_id)
                               ELSE ops.callback_default_at(k.tenant_id) END);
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
