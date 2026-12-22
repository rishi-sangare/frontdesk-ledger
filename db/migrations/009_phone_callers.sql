-- Calls that arrive by phone carry the caller's own number in every event. It is not kept:
-- the number (and any extra SIP headers) is removed before the event is stored, and only
-- its last two digits go on the call row, the same way a customer's number is kept.
-- Browser calls have no number, so nothing changes for them.

CREATE OR REPLACE FUNCTION ops.on_call_event(p_body jsonb) RETURNS jsonb
LANGUAGE plpgsql AS $$
DECLARE
    v_side  text := CASE WHEN p_body#>>'{call,direction}' = 'outbound' THEN 'to_number' ELSE 'from_number' END;
    v_digits text := regexp_replace(coalesce(p_body->'call'->>v_side, ''), '\D', '', 'g');
    b       jsonb := CASE WHEN jsonb_typeof(p_body->'call') = 'object'
                          THEN jsonb_set(p_body, '{call}', (p_body->'call') - v_side - 'custom_sip_headers')
                          ELSE p_body END;
    r       jsonb := ops.call_event(b);
    v_lead  text := p_body#>>'{call,metadata,lead}';
    v_call  text := p_body#>>'{call,call_id}';
    v_fault text := p_body#>>'{call,metadata,fault}';
BEGIN
    IF (r->>'stored')::boolean AND length(v_digits) >= 2 THEN
        UPDATE ops.calls SET caller_last2 = right(v_digits, 2) WHERE call_id = v_call AND caller_last2 IS NULL;
    END IF;
    IF (r->>'stored')::boolean AND v_lead IS NOT NULL AND p_body#>>'{call,start_timestamp}' ~ '^[0-9]+$' THEN
        UPDATE ops.leads
        SET call_id = v_call,
            ring_ms = greatest(0, (extract(epoch FROM to_timestamp((p_body#>>'{call,start_timestamp}')::numeric / 1000)
                                                   - created_at) * 1000)::int)
        WHERE token = v_lead AND call_id IS NULL;
    END IF;
    -- Same rule as the tool dispatcher: a known fault, and only for a company that allows it.
    IF (r->>'stored')::boolean AND v_fault IN ('lost_booking', 'wrong_time', 'lost_reply', 'tool_down', 'slow_tool') THEN
        UPDATE ops.calls c SET fault = v_fault,
               origin = CASE WHEN c.origin = 'simulated' THEN c.origin ELSE 'injected' END
        WHERE c.call_id = v_call AND c.fault IS NULL
          AND (SELECT chaos FROM ops.tenants t WHERE t.id = c.tenant_id);
    END IF;
    RETURN r || jsonb_build_object(
        'call_id', v_call,
        'start_followup', (r->>'stored')::boolean AND p_body->>'event' = 'call_analyzed');
END;
$$;
