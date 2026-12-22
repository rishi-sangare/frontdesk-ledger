-- The title of a mirrored visit is what a person reads in the calendar, so it is written
-- for a person: "Water heater visit BW1104 (Crew A)", not "Water_Heater visit BW1104 (crew-a)".
-- Nothing else about the claim changes.

CREATE OR REPLACE FUNCTION ops.outbox_claim(p_limit int DEFAULT 10)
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
        'title', upper(left(j.words, 1)) || substr(j.words, 2) || ' visit ' || b.ref
                 || ' (' || coalesce(c.name, b.crew_id) || ')')
    FROM leased l
    JOIN ops.bookings b ON b.id = l.booking_id
    LEFT JOIN ops.crews c ON c.tenant_id = b.tenant_id AND c.id = b.crew_id
    CROSS JOIN LATERAL (SELECT lower(replace(b.job_type, '_', ' ')) AS words) j
    ORDER BY l.id;
END;
$$;
