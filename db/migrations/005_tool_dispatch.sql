-- The one function n8n calls for every tool the voice agent uses, plus the two small
-- pieces around it: remembering signatures, and counting browser calls.
--
-- Why one function: this path runs while a caller is waiting on the line. n8n checks the
-- signature and makes a single query. Everything that must be true together (the call row,
-- the argument check, the tool itself, the log row) happens in one transaction here.

-- What the agent says when something went wrong on our side. Never a raw error.
CREATE FUNCTION ops.sorry_line() RETURNS text LANGUAGE sql IMMUTABLE AS $$
    SELECT 'I couldn''t confirm that just now. I can have someone from the office call you back.'::text;
$$;

CREATE FUNCTION ops.tool_dispatch(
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

    -- First tool call of a call creates its row. The events workflow fills in the rest later.
    INSERT INTO ops.calls (call_id, tenant_id, channel, origin, started_at, build_hash)
    VALUES (v_call_id, v_tenant,
            CASE WHEN p_call->>'call_type' = 'phone_call' THEN 'phone' ELSE 'web' END,
            CASE WHEN v_origin IN ('injected', 'simulated') THEN v_origin ELSE 'organic' END,
            CASE WHEN p_call->>'start_timestamp' ~ '^[0-9]+$'
                 THEN to_timestamp((p_call->>'start_timestamp')::numeric / 1000) END,
            v_build)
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

    INSERT INTO ops.tool_calls (call_id, tenant_id, tool, args_hash, result_code, ok, say, ms)
    VALUES (v_call_id, v_tenant, left(coalesce(p_tool, '(none)'), 60),
            encode(sha256(convert_to(a::text, 'UTF8')), 'hex'),
            r->>'code', (r->>'ok')::boolean, r->>'say',
            (extract(epoch FROM clock_timestamp() - v_started) * 1000)::int);
    RETURN r;
END;
$$;

-- Called by the signature check in n8n after it has compared the digest.
-- A good signature is remembered for 15 minutes, so a copy of the same request can be told
-- apart from a new one. A bad one leaves a row in security_events.
CREATE FUNCTION ops.signature_result(
    p_valid boolean, p_digest text, p_reason text, p_detail jsonb DEFAULT '{}'::jsonb)
RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE
    n int;
BEGIN
    IF NOT coalesce(p_valid, false) THEN
        INSERT INTO ops.security_events (kind, detail)
        VALUES ('bad_signature', jsonb_build_object('reason', p_reason) || coalesce(p_detail, '{}'::jsonb));
        RETURN jsonb_build_object('replay', false);
    END IF;
    DELETE FROM ops.seen_signatures WHERE seen_at < now() - interval '15 minutes';
    INSERT INTO ops.seen_signatures (digest) VALUES (p_digest) ON CONFLICT DO NOTHING;
    GET DIAGNOSTICS n = ROW_COUNT;
    RETURN jsonb_build_object('replay', n = 0);
END;
$$;

-- Browser calls the public page has started. The checker owns this table: it is how the
-- per-visitor and per-day limits are counted. No IP address is stored, only a daily hash.
CREATE TABLE ledger.web_calls (
    id          bigserial PRIMARY KEY,
    tenant_id   text NOT NULL,
    visitor     text NOT NULL,
    call_id     text,
    outcome     text NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX web_calls_created_at ON ledger.web_calls (created_at);
