-- On a real call the "call_started" event arrives before the first tool call, so the call's
-- row was created without its fault (the simulator calls a tool first, which hid this).
-- The fault itself was applied correctly; only the label on the call was missing.

CREATE OR REPLACE FUNCTION ops.on_call_event(p_body jsonb) RETURNS jsonb
LANGUAGE plpgsql AS $$
DECLARE
    r jsonb := ops.call_event(p_body);
    v_lead  text := p_body#>>'{call,metadata,lead}';
    v_call  text := p_body#>>'{call,call_id}';
    v_fault text := p_body#>>'{call,metadata,fault}';
BEGIN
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

-- Calls already stored without their label.
UPDATE ops.calls c SET fault = e.fault
FROM (SELECT DISTINCT ON (call_id) call_id, payload#>>'{metadata,fault}' AS fault
      FROM ops.call_events WHERE payload#>>'{metadata,fault}' IS NOT NULL ORDER BY call_id, id) e
WHERE c.call_id = e.call_id AND c.fault IS NULL
  AND e.fault IN ('lost_booking', 'wrong_time', 'lost_reply', 'tool_down', 'slow_tool');
