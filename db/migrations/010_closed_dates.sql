-- A company can close on named dates (public holidays) with `closed_dates` in its tenant
-- file. No window exists on such a date, so nothing is offered and nothing can be booked
-- there, and the caller is told why instead of "nothing open". A day that has already
-- passed gets its own answer for the same reason.

CREATE OR REPLACE FUNCTION ops.windows(p_tenant text, p_from date, p_to date)
RETURNS TABLE (slot_start timestamptz, slot_end timestamptz)
LANGUAGE sql STABLE AS $$
    SELECT s.local_start AT TIME ZONE t.timezone,
           (s.local_start + w.win) AT TIME ZONE t.timezone
    FROM ops.tenants t
    CROSS JOIN LATERAL (
        SELECT make_interval(mins => coalesce((t.config->>'window_minutes')::int, 120)) AS win
    ) w
    CROSS JOIN LATERAL generate_series(p_from::timestamp, p_to::timestamp, interval '1 day') AS g(d)
    CROSS JOIN LATERAL (SELECT t.config->'hours'->to_char(g.d, 'dy') AS h) hh
    CROSS JOIN LATERAL generate_series(
        g.d::date + (hh.h->>0)::time,
        g.d::date + (hh.h->>1)::time - w.win,
        w.win
    ) AS s(local_start)
    WHERE t.id = p_tenant AND jsonb_typeof(hh.h) = 'array'
      AND NOT EXISTS (
          SELECT 1 FROM jsonb_array_elements(
              CASE WHEN jsonb_typeof(t.config->'closed_dates') = 'array' THEN t.config->'closed_dates' ELSE '[]'::jsonb END) cd
          WHERE cd->>'date' = to_char(g.d, 'YYYY-MM-DD'));
$$;

CREATE OR REPLACE FUNCTION ops.get_open_slots(
    p_tenant text, p_day_hint text DEFAULT NULL, p_limit int DEFAULT 3, p_now timestamptz DEFAULT now())
RETURNS jsonb LANGUAGE plpgsql STABLE AS $$
DECLARE
    t ops.tenants := ops.require_tenant(p_tenant);
    r tstzrange := ops.bookable_range(p_tenant, p_now);
    v_day date;
    v_slots jsonb;
    v_code text := 'SLOTS';
    v_lead text := 'I have ';
    v_closed text;
BEGIN
    BEGIN
        v_day := nullif(trim(p_day_hint), '')::date;
    EXCEPTION WHEN others THEN
        v_day := NULL;
    END;

    IF v_day IS NOT NULL THEN
        SELECT jsonb_agg(ops.slot_json(s.slot_start, s.slot_end, t.timezone) ORDER BY s.slot_start) INTO v_slots
        FROM (SELECT * FROM ops.open_slots(p_tenant, lower(r), upper(r)) o
              WHERE (o.slot_start AT TIME ZONE t.timezone)::date = v_day
              ORDER BY o.slot_start LIMIT p_limit) s;
        IF v_slots IS NULL THEN
            SELECT coalesce(nullif(trim(cd->>'name'), ''), 'a holiday') INTO v_closed
            FROM jsonb_array_elements(
                CASE WHEN jsonb_typeof(t.config->'closed_dates') = 'array' THEN t.config->'closed_dates' ELSE '[]'::jsonb END) cd
            WHERE cd->>'date' = to_char(v_day, 'YYYY-MM-DD');
            IF v_day < (p_now AT TIME ZONE t.timezone)::date THEN
                v_code := 'DAY_PASSED';
                v_lead := to_char(v_day, 'FMDay, FMMonth FMDDth') || ' has already passed. The soonest I have is ';
            ELSIF v_closed IS NOT NULL THEN
                v_code := 'CLOSED_THAT_DAY';
                v_lead := 'We''re closed on ' || to_char(v_day, 'FMDay, FMMonth FMDDth') || ' for ' || v_closed
                          || '. The closest I have is ';
            ELSE
                v_code := 'NO_SLOTS_THAT_DAY';
                v_lead := 'I don''t have anything open on ' || to_char(v_day, 'FMDay, FMMonth FMDDth') || '. The closest I have is ';
            END IF;
        END IF;
    END IF;

    IF v_slots IS NULL THEN
        SELECT jsonb_agg(ops.slot_json(s.slot_start, s.slot_end, t.timezone) ORDER BY s.slot_start) INTO v_slots
        FROM (SELECT * FROM ops.open_slots(p_tenant, lower(r), upper(r)) o
              ORDER BY CASE WHEN v_day IS NULL OR v_code = 'DAY_PASSED' THEN 0
                            ELSE abs((o.slot_start AT TIME ZONE t.timezone)::date - v_day) END,
                       o.slot_start
              LIMIT p_limit) s;
    END IF;

    IF v_slots IS NULL THEN
        RETURN ops.result(false, 'NO_SLOTS',
            'I don''t have any openings in the next two weeks. I can have someone call you back.');
    END IF;

    RETURN ops.result(true, v_code,
        v_lead || (SELECT string_agg(a->>'label', ', or ') FROM jsonb_array_elements(v_slots) a) || '.',
        jsonb_build_object('slots', v_slots));
END;
$$;
