-- The booking protocol. Every tool the voice agent can call ends in one of these
-- functions, and every one returns the same shape:
--
--   { "ok": true|false, "code": "BOOKED", "say": "...", "facts": { ... } }
--
-- "say" is the only sentence the agent is allowed to use to confirm anything.
-- It is built from the row that was written and read back, never from the request.

-- ---------------------------------------------------------------- helpers

CREATE FUNCTION ops.norm_phone(p_phone text) RETURNS text
LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE
        WHEN length(d) = 10 THEN '1' || d
        WHEN length(d) BETWEEN 11 AND 15 THEN d
        ELSE NULL
    END
    FROM (SELECT regexp_replace(coalesce(p_phone, ''), '[^0-9]', '', 'g') AS d) x;
$$;

CREATE FUNCTION ops.phone_hash(p_tenant text, p_phone text) RETURNS text
LANGUAGE sql IMMUTABLE AS $$
    SELECT encode(public.digest(p_tenant || ':' || ops.norm_phone(p_phone), 'sha256'), 'hex');
$$;

CREATE FUNCTION ops.norm_ref(p_ref text) RETURNS text
LANGUAGE sql IMMUTABLE AS $$
    SELECT upper(regexp_replace(coalesce(p_ref, ''), '[^A-Za-z0-9]', '', 'g'));
$$;

-- "BW1042" -> "B W 1 0 4 2", so the voice reads it one character at a time.
CREATE FUNCTION ops.say_ref(p_ref text) RETURNS text
LANGUAGE sql IMMUTABLE AS $$
    SELECT trim(regexp_replace(p_ref, '(.)', '\1 ', 'g'));
$$;

CREATE FUNCTION ops.say_clock(p_local timestamp, p_with_meridiem boolean) RETURNS text
LANGUAGE sql IMMUTABLE AS $$
    SELECT to_char(p_local, CASE WHEN extract(minute FROM p_local) = 0 THEN 'FMHH12' ELSE 'FMHH12:MI' END)
        || CASE WHEN p_with_meridiem THEN to_char(p_local, ' am') ELSE '' END;
$$;

-- "Tuesday, December 22nd, between 2 and 4 pm"
CREATE FUNCTION ops.say_window(p_during tstzrange, p_tz text) RETURNS text
LANGUAGE sql STABLE AS $$
    SELECT to_char(s, 'FMDay, FMMonth FMDDth') || ', between '
        || ops.say_clock(s, to_char(s, 'am') <> to_char(e, 'am'))
        || ' and ' || ops.say_clock(e, true)
    FROM (SELECT lower(p_during) AT TIME ZONE p_tz AS s, upper(p_during) AT TIME ZONE p_tz AS e) x;
$$;

CREATE FUNCTION ops.slot_id(p_start timestamptz, p_tz text) RETURNS text
LANGUAGE sql STABLE AS $$
    SELECT to_char(p_start AT TIME ZONE p_tz, 'YYYY-MM-DD"T"HH24:MI');
$$;

CREATE FUNCTION ops.result(p_ok boolean, p_code text, p_say text, p_facts jsonb DEFAULT '{}'::jsonb)
RETURNS jsonb LANGUAGE sql IMMUTABLE AS $$
    SELECT jsonb_build_object('ok', p_ok, 'code', p_code, 'say', p_say, 'facts', coalesce(p_facts, '{}'::jsonb));
$$;

-- ---------------------------------------------------------------- slots

-- Every arrival window the company offers between two local dates, from its opening hours.
CREATE FUNCTION ops.windows(p_tenant text, p_from date, p_to date)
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
    WHERE t.id = p_tenant AND jsonb_typeof(hh.h) = 'array';
$$;

-- Windows that still have at least one free crew.
CREATE FUNCTION ops.open_slots(p_tenant text, p_from timestamptz, p_to timestamptz)
RETURNS TABLE (slot_start timestamptz, slot_end timestamptz, free_crews int)
LANGUAGE sql STABLE AS $$
    SELECT w.slot_start, w.slot_end, count(*)::int
    FROM ops.tenants t
    CROSS JOIN LATERAL ops.windows(
        t.id, (p_from AT TIME ZONE t.timezone)::date, (p_to AT TIME ZONE t.timezone)::date
    ) w
    JOIN ops.crews c ON c.tenant_id = t.id AND c.active
    WHERE t.id = p_tenant
      AND w.slot_start >= p_from AND w.slot_start < p_to
      AND NOT EXISTS (
          SELECT 1 FROM ops.bookings b
          WHERE b.tenant_id = t.id AND b.crew_id = c.id AND b.status = 'confirmed'
            AND b.during && tstzrange(w.slot_start, w.slot_end))
      AND NOT EXISTS (
          SELECT 1 FROM ops.busy_blocks k
          WHERE k.tenant_id = t.id AND (k.crew_id IS NULL OR k.crew_id = c.id)
            AND k.during && tstzrange(w.slot_start, w.slot_end))
    GROUP BY w.slot_start, w.slot_end
    ORDER BY w.slot_start;
$$;

-- The earliest and latest start the agent may offer right now.
CREATE FUNCTION ops.bookable_range(p_tenant text, p_now timestamptz)
RETURNS tstzrange LANGUAGE sql STABLE AS $$
    SELECT tstzrange(
        p_now + make_interval(mins => coalesce((config->>'lead_minutes')::int, 120)),
        p_now + make_interval(days => coalesce((config->>'horizon_days')::int, 14)))
    FROM ops.tenants WHERE id = p_tenant;
$$;

-- A slot id is valid only if it is exactly one of the company's windows.
CREATE FUNCTION ops.parse_slot(p_tenant text, p_slot_id text) RETURNS tstzrange
LANGUAGE plpgsql STABLE AS $$
DECLARE
    v_local timestamp;
    v_range tstzrange;
BEGIN
    BEGIN
        v_local := p_slot_id::timestamp;
    EXCEPTION WHEN others THEN
        RETURN NULL;
    END;
    SELECT tstzrange(w.slot_start, w.slot_end) INTO v_range
    FROM ops.tenants t
    CROSS JOIN LATERAL ops.windows(t.id, v_local::date, v_local::date) w
    WHERE t.id = p_tenant AND w.slot_start = v_local AT TIME ZONE t.timezone;
    RETURN v_range;
END;
$$;

CREATE FUNCTION ops.slot_json(p_start timestamptz, p_end timestamptz, p_tz text) RETURNS jsonb
LANGUAGE sql STABLE AS $$
    SELECT jsonb_build_object(
        'slot_id', ops.slot_id(p_start, p_tz),
        'label', ops.say_window(tstzrange(p_start, p_end), p_tz));
$$;

-- Up to p_limit open windows closest to the one the caller wanted.
CREATE FUNCTION ops.alternatives(p_tenant text, p_wanted timestamptz, p_now timestamptz, p_limit int DEFAULT 2)
RETURNS jsonb LANGUAGE sql STABLE AS $$
    SELECT coalesce(jsonb_agg(ops.slot_json(x.slot_start, x.slot_end, x.tz) ORDER BY x.slot_start), '[]'::jsonb)
    FROM (
        SELECT s.slot_start, s.slot_end, t.timezone AS tz
        FROM ops.tenants t
        CROSS JOIN LATERAL ops.bookable_range(t.id, p_now) r
        CROSS JOIN LATERAL ops.open_slots(t.id, lower(r), upper(r)) s
        WHERE t.id = p_tenant AND s.slot_start <> p_wanted
        ORDER BY abs(extract(epoch FROM s.slot_start - p_wanted))
        LIMIT p_limit
    ) x;
$$;

CREATE FUNCTION ops.say_alternatives(p_alts jsonb) RETURNS text
LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE WHEN jsonb_array_length(p_alts) = 0
        THEN 'I don''t have another opening close to that. I can have someone call you back.'
        ELSE 'I have ' || (SELECT string_agg(a->>'label', ', or ') FROM jsonb_array_elements(p_alts) a) || '.'
    END;
$$;

-- ---------------------------------------------------------------- idempotency

-- Returns the stored answer if this exact action already succeeded on this call, else NULL.
-- A second request with the same key waits here until the first one commits.
CREATE FUNCTION ops.attempt_begin(p_key text, p_tenant text, p_call_id text, p_action text)
RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE
    v_result jsonb;
BEGIN
    INSERT INTO ops.booking_attempts (idem_key, tenant_id, call_id, action)
    VALUES (p_key, p_tenant, p_call_id, p_action)
    ON CONFLICT (idem_key) DO NOTHING;
    IF FOUND THEN
        RETURN NULL;
    END IF;
    SELECT result INTO v_result FROM ops.booking_attempts WHERE idem_key = p_key;
    RETURN v_result || jsonb_build_object('replayed', true);
END;
$$;

-- Keep the answer only if something was changed. A refusal can be retried with better input.
CREATE FUNCTION ops.attempt_end(p_key text, p_result jsonb) RETURNS jsonb
LANGUAGE plpgsql AS $$
BEGIN
    IF (p_result->>'ok')::boolean THEN
        UPDATE ops.booking_attempts SET result = p_result WHERE idem_key = p_key;
    ELSE
        DELETE FROM ops.booking_attempts WHERE idem_key = p_key;
    END IF;
    RETURN p_result;
END;
$$;

CREATE FUNCTION ops.require_tenant(p_tenant text) RETURNS ops.tenants
LANGUAGE plpgsql STABLE AS $$
DECLARE
    t ops.tenants;
BEGIN
    SELECT * INTO t FROM ops.tenants WHERE id = p_tenant;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'unknown tenant %', p_tenant USING ERRCODE = 'P0002';
    END IF;
    RETURN t;
END;
$$;

CREATE FUNCTION ops.queue_mirror(p_tenant text, p_booking_id bigint, p_action text) RETURNS void
LANGUAGE sql AS $$
    INSERT INTO ops.outbox (tenant_id, booking_id, kind, action)
    VALUES (p_tenant, p_booking_id, 'calendar', p_action), (p_tenant, p_booking_id, 'sheet', 'upsert');
$$;

CREATE FUNCTION ops.booking_facts(b ops.bookings, p_tz text) RETURNS jsonb
LANGUAGE sql STABLE AS $$
    SELECT jsonb_build_object(
        'booking_id', b.id, 'ref', b.ref, 'status', b.status, 'crew', b.crew_id,
        'slot_id', ops.slot_id(lower(b.during), p_tz),
        'start', lower(b.during), 'end', upper(b.during),
        'zip', b.zip, 'job_type', b.job_type);
$$;

-- ---------------------------------------------------------------- tools

CREATE FUNCTION ops.check_service_area(p_tenant text, p_zip text) RETURNS jsonb
LANGUAGE plpgsql STABLE AS $$
DECLARE
    t ops.tenants := ops.require_tenant(p_tenant);
    v_zip text := substring(regexp_replace(coalesce(p_zip, ''), '[^0-9]', '', 'g') FROM 1 FOR 5);
BEGIN
    IF v_zip !~ '^[0-9]{5}$' THEN
        RETURN ops.result(false, 'NEED_ZIP', 'I need the five digit ZIP code for the address.');
    END IF;
    IF EXISTS (SELECT 1 FROM ops.service_zips WHERE tenant_id = p_tenant AND zip = v_zip) THEN
        RETURN ops.result(true, 'IN_AREA', 'Good news, we cover that area.', jsonb_build_object('zip', v_zip));
    END IF;
    RETURN ops.result(true, 'OUT_OF_AREA',
        'I''m sorry, that ZIP code is outside the area ' || t.name || ' covers, so I can''t book a visit there.',
        jsonb_build_object('zip', v_zip));
END;
$$;

CREATE FUNCTION ops.get_open_slots(
    p_tenant text, p_day_hint text DEFAULT NULL, p_limit int DEFAULT 3, p_now timestamptz DEFAULT now())
RETURNS jsonb LANGUAGE plpgsql STABLE AS $$
DECLARE
    t ops.tenants := ops.require_tenant(p_tenant);
    r tstzrange := ops.bookable_range(p_tenant, p_now);
    v_day date;
    v_slots jsonb;
    v_code text := 'SLOTS';
    v_lead text := 'I have ';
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
            v_code := 'NO_SLOTS_THAT_DAY';
            v_lead := 'I don''t have anything open on ' || to_char(v_day, 'FMDay, FMMonth FMDDth') || '. The closest I have is ';
        END IF;
    END IF;

    IF v_slots IS NULL THEN
        SELECT jsonb_agg(ops.slot_json(s.slot_start, s.slot_end, t.timezone) ORDER BY s.slot_start) INTO v_slots
        FROM (SELECT * FROM ops.open_slots(p_tenant, lower(r), upper(r)) o
              ORDER BY CASE WHEN v_day IS NULL THEN 0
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

CREATE FUNCTION ops.book_visit(
    p_tenant text, p_call_id text, p_slot_id text, p_name text, p_phone text,
    p_address text, p_zip text, p_issue text,
    p_job_type text DEFAULT 'general', p_build_hash text DEFAULT NULL,
    p_now timestamptz DEFAULT now())
RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE
    t ops.tenants := ops.require_tenant(p_tenant);
    v_key text;
    v_replay jsonb;
    v_result jsonb;
    v_during tstzrange;
    v_range tstzrange := ops.bookable_range(p_tenant, p_now);
    v_alts jsonb;
    v_customer bigint;
    v_crew text;
    v_id bigint;
    b ops.bookings;
    v_zip text := substring(regexp_replace(coalesce(p_zip, ''), '[^0-9]', '', 'g') FROM 1 FOR 5);
BEGIN
    IF coalesce(p_call_id, '') = '' OR coalesce(p_slot_id, '') = '' THEN
        RAISE EXCEPTION 'call_id and slot_id are required' USING ERRCODE = '22023';
    END IF;

    v_key := p_call_id || ':book:' || p_slot_id;
    v_replay := ops.attempt_begin(v_key, p_tenant, p_call_id, 'book');
    IF v_replay IS NOT NULL THEN
        RETURN v_replay;
    END IF;

    v_during := ops.parse_slot(p_tenant, p_slot_id);

    IF ops.norm_phone(p_phone) IS NULL THEN
        v_result := ops.result(false, 'NEED_PHONE', 'I need a phone number with the area code before I can book that.');
    ELSIF v_zip !~ '^[0-9]{5}$' THEN
        v_result := ops.result(false, 'NEED_ZIP', 'I need the five digit ZIP code for the address.');
    ELSIF coalesce(trim(p_address), '') = '' THEN
        v_result := ops.result(false, 'NEED_ADDRESS', 'I need the street address for the visit.');
    ELSIF NOT EXISTS (SELECT 1 FROM ops.service_zips WHERE tenant_id = p_tenant AND zip = v_zip) THEN
        v_result := ops.result(false, 'OUT_OF_AREA',
            'I''m sorry, that ZIP code is outside the area ' || t.name || ' covers, so I can''t book a visit there.');
    ELSIF v_during IS NULL OR NOT (v_range @> lower(v_during)) THEN
        v_alts := ops.alternatives(p_tenant, coalesce(lower(v_during), lower(v_range)), p_now);
        v_result := ops.result(false, 'SLOT_NOT_AVAILABLE',
            'I can''t book that time. ' || ops.say_alternatives(v_alts), jsonb_build_object('alternatives', v_alts));
    ELSE
        SELECT * INTO b FROM ops.bookings
        WHERE tenant_id = p_tenant AND call_id = p_call_id AND status = 'confirmed' LIMIT 1;
        IF FOUND THEN
            v_result := ops.result(false, 'ALREADY_BOOKED',
                'You already have a visit booked on this call for ' || ops.say_window(b.during, t.timezone)
                || '. I can move it to a different time if you like.', ops.booking_facts(b, t.timezone));
        END IF;
    END IF;

    IF v_result IS NOT NULL THEN
        RETURN ops.attempt_end(v_key, v_result);
    END IF;

    INSERT INTO ops.customers (tenant_id, phone_hash, phone_last2, first_name)
    VALUES (p_tenant, ops.phone_hash(p_tenant, p_phone), right(ops.norm_phone(p_phone), 2),
            nullif(split_part(trim(coalesce(p_name, '')), ' ', 1), ''))
    ON CONFLICT (tenant_id, phone_hash)
    DO UPDATE SET first_name = coalesce(EXCLUDED.first_name, ops.customers.first_name)
    RETURNING id INTO v_customer;

    -- Try each crew in turn. The exclusion constraint is the judge: if another caller
    -- took this crew's window a moment ago, the insert fails and we try the next crew.
    FOR v_crew IN
        SELECT c.id FROM ops.crews c
        WHERE c.tenant_id = p_tenant AND c.active
          AND NOT EXISTS (
              SELECT 1 FROM ops.busy_blocks k
              WHERE k.tenant_id = p_tenant AND (k.crew_id IS NULL OR k.crew_id = c.id) AND k.during && v_during)
        ORDER BY c.id
    LOOP
        BEGIN
            INSERT INTO ops.bookings
                (ref, tenant_id, customer_id, crew_id, during, job_type, issue, address, zip, call_id, build_hash)
            VALUES
                (t.ref_prefix || nextval('ops.booking_ref_seq'), p_tenant, v_customer, v_crew, v_during,
                 coalesce(nullif(trim(p_job_type), ''), 'general'), p_issue, trim(p_address), v_zip, p_call_id, p_build_hash)
            RETURNING id INTO v_id;
            EXIT;
        EXCEPTION WHEN exclusion_violation THEN
            v_id := NULL;
        END;
    END LOOP;

    IF v_id IS NULL THEN
        v_alts := ops.alternatives(p_tenant, lower(v_during), p_now);
        RETURN ops.attempt_end(v_key, ops.result(false, 'SLOT_TAKEN',
            'That time was just taken. ' || ops.say_alternatives(v_alts), jsonb_build_object('alternatives', v_alts)));
    END IF;

    -- Read the row back. The sentence the caller hears is built from what is stored.
    SELECT * INTO STRICT b FROM ops.bookings WHERE id = v_id;
    PERFORM ops.queue_mirror(p_tenant, b.id, 'upsert');

    RETURN ops.attempt_end(v_key, ops.result(true, 'BOOKED',
        'You''re booked for ' || ops.say_window(b.during, t.timezone)
        || '. Your reference is ' || ops.say_ref(b.ref) || '.',
        ops.booking_facts(b, t.timezone)));
END;
$$;

-- A booking can only be looked up, moved or cancelled with the phone number it was made under.
CREATE FUNCTION ops.find_booking(p_tenant text, p_phone text, p_now timestamptz DEFAULT now())
RETURNS jsonb LANGUAGE plpgsql STABLE AS $$
DECLARE
    t ops.tenants := ops.require_tenant(p_tenant);
    v_list jsonb;
BEGIN
    IF ops.norm_phone(p_phone) IS NULL THEN
        RETURN ops.result(false, 'NEED_PHONE', 'I need the phone number the visit was booked under, with the area code.');
    END IF;
    SELECT jsonb_agg(ops.booking_facts(b, t.timezone)
                     || jsonb_build_object('label', ops.say_window(b.during, t.timezone))
                     ORDER BY lower(b.during))
    INTO v_list
    FROM ops.bookings b
    JOIN ops.customers c ON c.id = b.customer_id
    WHERE b.tenant_id = p_tenant AND b.status = 'confirmed' AND upper(b.during) > p_now
      AND c.phone_hash = ops.phone_hash(p_tenant, p_phone);
    IF v_list IS NULL THEN
        RETURN ops.result(true, 'NONE', 'I don''t see an upcoming visit under that phone number.',
                          jsonb_build_object('bookings', '[]'::jsonb));
    END IF;
    RETURN ops.result(true, 'FOUND',
        'I see a visit on ' || (v_list->0->>'label') || ', reference ' || ops.say_ref(v_list->0->>'ref') || '.',
        jsonb_build_object('bookings', v_list));
END;
$$;

CREATE FUNCTION ops.owned_booking(p_tenant text, p_ref text, p_phone text) RETURNS ops.bookings
LANGUAGE sql STABLE AS $$
    SELECT b.* FROM ops.bookings b
    JOIN ops.customers c ON c.id = b.customer_id
    WHERE b.tenant_id = p_tenant AND b.ref = ops.norm_ref(p_ref)
      AND ops.norm_phone(p_phone) IS NOT NULL
      AND c.phone_hash = ops.phone_hash(p_tenant, p_phone);
$$;

CREATE FUNCTION ops.reschedule_visit(
    p_tenant text, p_call_id text, p_ref text, p_phone text, p_slot_id text,
    p_now timestamptz DEFAULT now())
RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE
    t ops.tenants := ops.require_tenant(p_tenant);
    v_key text := p_call_id || ':move:' || ops.norm_ref(p_ref) || ':' || coalesce(p_slot_id, '');
    v_replay jsonb;
    v_during tstzrange := ops.parse_slot(p_tenant, p_slot_id);
    v_range tstzrange := ops.bookable_range(p_tenant, p_now);
    v_alts jsonb;
    b ops.bookings;
    v_crew text;
    v_done boolean := false;
BEGIN
    IF coalesce(p_call_id, '') = '' THEN
        RAISE EXCEPTION 'call_id is required' USING ERRCODE = '22023';
    END IF;
    v_replay := ops.attempt_begin(v_key, p_tenant, p_call_id, 'move');
    IF v_replay IS NOT NULL THEN
        RETURN v_replay;
    END IF;

    b := ops.owned_booking(p_tenant, p_ref, p_phone);
    IF b.id IS NULL OR b.status <> 'confirmed' THEN
        RETURN ops.attempt_end(v_key, ops.result(false, 'NOT_FOUND',
            'I can''t find an active visit with that reference and phone number.'));
    END IF;
    IF v_during IS NULL OR NOT (v_range @> lower(v_during)) THEN
        v_alts := ops.alternatives(p_tenant, coalesce(lower(v_during), lower(v_range)), p_now);
        RETURN ops.attempt_end(v_key, ops.result(false, 'SLOT_NOT_AVAILABLE',
            'I can''t move it to that time. ' || ops.say_alternatives(v_alts), jsonb_build_object('alternatives', v_alts)));
    END IF;
    IF v_during = b.during THEN
        RETURN ops.attempt_end(v_key, ops.result(true, 'UNCHANGED',
            'Your visit is already set for ' || ops.say_window(b.during, t.timezone) || '.', ops.booking_facts(b, t.timezone)));
    END IF;

    -- Keep the same crew if it is free, otherwise any crew that is.
    FOR v_crew IN
        SELECT c.id FROM ops.crews c
        WHERE c.tenant_id = p_tenant AND c.active
          AND NOT EXISTS (
              SELECT 1 FROM ops.busy_blocks k
              WHERE k.tenant_id = p_tenant AND (k.crew_id IS NULL OR k.crew_id = c.id) AND k.during && v_during)
        ORDER BY (c.id <> b.crew_id), c.id
    LOOP
        BEGIN
            UPDATE ops.bookings SET during = v_during, crew_id = v_crew, updated_at = now() WHERE id = b.id;
            v_done := true;
            EXIT;
        EXCEPTION WHEN exclusion_violation THEN
            v_done := false;
        END;
    END LOOP;

    IF NOT v_done THEN
        v_alts := ops.alternatives(p_tenant, lower(v_during), p_now);
        RETURN ops.attempt_end(v_key, ops.result(false, 'SLOT_TAKEN',
            'That time was just taken, so your visit is still where it was. ' || ops.say_alternatives(v_alts),
            jsonb_build_object('alternatives', v_alts)));
    END IF;

    SELECT * INTO STRICT b FROM ops.bookings WHERE id = b.id;
    PERFORM ops.queue_mirror(p_tenant, b.id, 'upsert');
    RETURN ops.attempt_end(v_key, ops.result(true, 'RESCHEDULED',
        'I''ve moved your visit to ' || ops.say_window(b.during, t.timezone)
        || '. Your reference is still ' || ops.say_ref(b.ref) || '.', ops.booking_facts(b, t.timezone)));
END;
$$;

CREATE FUNCTION ops.cancel_visit(p_tenant text, p_call_id text, p_ref text, p_phone text)
RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE
    t ops.tenants := ops.require_tenant(p_tenant);
    b ops.bookings;
BEGIN
    b := ops.owned_booking(p_tenant, p_ref, p_phone);
    IF b.id IS NULL THEN
        RETURN ops.result(false, 'NOT_FOUND', 'I can''t find a visit with that reference and phone number.');
    END IF;
    -- Cancelling twice is the same as cancelling once.
    IF b.status = 'confirmed' THEN
        UPDATE ops.bookings SET status = 'cancelled', cancelled_at = now(), updated_at = now() WHERE id = b.id;
        PERFORM ops.queue_mirror(p_tenant, b.id, 'delete');
        SELECT * INTO STRICT b FROM ops.bookings WHERE id = b.id;
    END IF;
    IF b.status <> 'cancelled' THEN
        RETURN ops.result(false, 'NOT_FOUND', 'I can''t find an active visit with that reference and phone number.');
    END IF;
    RETURN ops.result(true, 'CANCELLED',
        'Your visit on ' || ops.say_window(b.during, t.timezone) || ' is cancelled.', ops.booking_facts(b, t.timezone));
END;
$$;

-- A promise that a person will call back. One per kind per call, with a deadline the
-- checker can hold the company to.
CREATE FUNCTION ops.create_callback(
    p_tenant text, p_call_id text, p_kind text, p_summary text, p_urgency text DEFAULT 'normal')
RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE
    t ops.tenants := ops.require_tenant(p_tenant);
    v_urgency text := CASE WHEN p_urgency = 'urgent' THEN 'urgent' ELSE 'normal' END;
    v_minutes int := coalesce((t.config->'callback_minutes'->>v_urgency)::int,
                              CASE WHEN v_urgency = 'urgent' THEN 15 ELSE 120 END);
    v_key text := p_call_id || ':task:' || p_kind;
    v_replay jsonb;
    v_id bigint;
BEGIN
    IF coalesce(p_call_id, '') = '' THEN
        RAISE EXCEPTION 'call_id is required' USING ERRCODE = '22023';
    END IF;
    v_replay := ops.attempt_begin(v_key, p_tenant, p_call_id, 'task');
    IF v_replay IS NOT NULL THEN
        RETURN v_replay;
    END IF;
    INSERT INTO ops.tasks (tenant_id, call_id, kind, summary, urgency, due_at)
    VALUES (p_tenant, p_call_id, p_kind, coalesce(nullif(trim(p_summary), ''), '(no details given)'),
            v_urgency, now() + make_interval(mins => v_minutes))
    RETURNING id INTO v_id;
    RETURN ops.attempt_end(v_key, ops.result(true,
        CASE WHEN v_urgency = 'urgent' THEN 'PAGED' ELSE 'MESSAGE_TAKEN' END,
        CASE WHEN v_urgency = 'urgent'
             THEN 'I''ve paged the on-call technician. Someone will call you back within ' || v_minutes || ' minutes.'
             ELSE 'I''ve taken a message. Someone will call you back within '
                  || CASE WHEN v_minutes % 60 = 0 AND v_minutes >= 60
                          THEN (v_minutes / 60) || CASE WHEN v_minutes = 60 THEN ' hour.' ELSE ' hours.' END
                          ELSE v_minutes || ' minutes.' END
        END,
        jsonb_build_object('task_id', v_id, 'callback_minutes', v_minutes, 'urgency', v_urgency)));
END;
$$;
