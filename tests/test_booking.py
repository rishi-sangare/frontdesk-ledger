"""The booking protocol: what the agent is allowed to say, and what must be true when it says it."""
import datetime as dt
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest

from conftest import NOW, TENANT, book, confirmed, connect

TUE_2PM = "2026-12-22T14:00"
TUE_4PM = "2026-12-22T16:00"
WED_10AM = "2026-12-23T10:00"


# ------------------------------------------------------------------ slots

def test_windows_follow_opening_hours(db):
    rows = db.execute(
        "SELECT (slot_start AT TIME ZONE 'America/New_York')::date AS d, count(*) AS n "
        "FROM ops.windows(%s, '2026-12-21', '2026-12-27') GROUP BY 1 ORDER BY 1", (TENANT,)).fetchall()
    by_day = {r["d"].strftime("%a"): r["n"] for r in rows}
    assert by_day == {"Mon": 5, "Tue": 5, "Wed": 5, "Thu": 5, "Sat": 3}  # closed on Sunday, and on Christmas Day (a Friday)


def test_open_slots_respect_lead_time(db):
    r = db.execute("SELECT ops.get_open_slots(%s, NULL, 3, %s) AS r", (TENANT, NOW)).fetchone()["r"]
    assert r["ok"] and r["code"] == "SLOTS"
    assert [s["slot_id"] for s in r["facts"]["slots"]] == ["2026-12-21T12:00", "2026-12-21T14:00", "2026-12-21T16:00"]
    assert r["say"].startswith("I have Monday, December 21st, between 12 and 2 pm, or ")


def test_open_slots_for_a_named_day(db):
    r = db.execute("SELECT ops.get_open_slots(%s, '2026-12-23', 2, %s) AS r", (TENANT, NOW)).fetchone()["r"]
    assert [s["label"] for s in r["facts"]["slots"]] == [
        "Wednesday, December 23rd, between 8 and 10 am",
        "Wednesday, December 23rd, between 10 am and 12 pm",
    ]


def test_closed_day_offers_the_nearest_day(db):
    r = db.execute("SELECT ops.get_open_slots(%s, '2026-12-27', 2, %s) AS r", (TENANT, NOW)).fetchone()["r"]
    assert r["ok"] and r["code"] == "NO_SLOTS_THAT_DAY"
    assert r["say"].startswith("I don't have anything open on Sunday, December 27th.")
    assert all(s["slot_id"][:10] in ("2026-12-26", "2026-12-28") for s in r["facts"]["slots"])


def test_service_area(db):
    area = lambda z: db.execute("SELECT ops.check_service_area(%s, %s) AS r", (TENANT, z)).fetchone()["r"]
    assert area("43215")["code"] == "IN_AREA"
    assert area("4 3 2 1 5")["code"] == "IN_AREA"
    assert area("90210")["code"] == "OUT_OF_AREA"
    assert area("abc")["code"] == "NEED_ZIP"


# ------------------------------------------------------------------ booking

def test_booking_is_confirmed_from_the_stored_row(db):
    r = book(db, "call_1", TUE_2PM)
    assert r["ok"] and r["code"] == "BOOKED"
    assert r["say"] == "You're booked for Tuesday, December 22nd, between 2 and 4 pm. Your reference is B W 1 0 4 2."

    rows = confirmed(db)
    assert len(rows) == 1
    b = rows[0]
    assert b["ref"] == "BW1042" == r["facts"]["ref"]
    assert b["during"].lower == dt.datetime(2026, 12, 22, 19, 0, tzinfo=dt.timezone.utc)  # 2 pm in Columbus
    assert b["during"].upper - b["during"].lower == dt.timedelta(hours=2)
    assert b["call_id"] == "call_1" and b["build_hash"] == "test-build"

    # The mirrors are queued in the same transaction as the booking.
    jobs = db.execute("SELECT kind, action, status FROM ops.outbox ORDER BY kind").fetchall()
    assert jobs == [
        {"kind": "calendar", "action": "upsert", "status": "pending"},
        {"kind": "sheet", "action": "upsert", "status": "pending"},
    ]


def test_phone_number_is_not_stored_in_the_clear(db):
    book(db, "call_1", TUE_2PM, phone="(614) 555-0142")
    c = db.execute("SELECT * FROM ops.customers").fetchone()
    assert c["phone_last2"] == "42" and c["first_name"] == "Dana"
    assert len(c["phone_hash"]) == 64 and "555" not in c["phone_hash"]
    dump = str(db.execute("SELECT * FROM ops.bookings").fetchall()) + str(db.execute("SELECT * FROM ops.booking_attempts").fetchall())
    assert "6145550142" not in dump and "555-0142" not in dump


def test_retry_of_the_same_booking_changes_nothing(db):
    first = book(db, "call_1", TUE_2PM)
    again = book(db, "call_1", TUE_2PM)
    assert again["replayed"] is True
    assert again["say"] == first["say"] and again["facts"]["ref"] == first["facts"]["ref"]
    assert len(confirmed(db)) == 1
    assert db.execute("SELECT count(*) AS n FROM ops.outbox").fetchone()["n"] == 2


def test_one_call_cannot_book_two_visits(db):
    book(db, "call_1", TUE_2PM)
    r = book(db, "call_1", WED_10AM)
    assert not r["ok"] and r["code"] == "ALREADY_BOOKED"
    assert "between 2 and 4 pm" in r["say"]
    assert len(confirmed(db)) == 1


def test_a_holiday_is_closed_and_the_caller_is_told_why(db):
    r = db.execute("SELECT ops.get_open_slots(%s, '2026-12-25', 3, %s) AS r", (TENANT, NOW)).fetchone()["r"]
    assert r["ok"] and r["code"] == "CLOSED_THAT_DAY"
    assert r["say"].startswith("We're closed on Friday, December 25th for Christmas Day. The closest I have is ")
    assert all(s["slot_id"][:10] in ("2026-12-24", "2026-12-26") for s in r["facts"]["slots"])
    soonest = db.execute("SELECT ops.get_open_slots(%s, NULL, 100, %s) AS r", (TENANT, NOW)).fetchone()["r"]
    days = {s["slot_id"][:10] for s in soonest["facts"]["slots"]}
    assert "2026-12-24" in days and "2026-12-26" in days and not days & {"2026-12-25", "2027-01-01"}


def test_a_day_that_has_passed_is_said_plainly(db):
    r = db.execute("SELECT ops.get_open_slots(%s, '2026-12-18', 2, %s) AS r", (TENANT, NOW)).fetchone()["r"]
    assert r["ok"] and r["code"] == "DAY_PASSED"
    assert r["say"].startswith("Friday, December 18th has already passed. The soonest I have is Monday, December 21st")


def test_the_front_desk_is_told_the_closed_dates(db):
    said = db.execute("SELECT config#>>'{agent_vars,hours_summary}' AS s FROM ops.tenants WHERE id = %s", (TENANT,)).fetchone()["s"]
    assert said.endswith("closed Sunday, closed December 25th (Christmas Day) and January 1st (New Year's Day)")


def test_two_crews_then_the_slot_is_full(db):
    a = book(db, "call_1", TUE_2PM, phone="6145550101")
    b = book(db, "call_2", TUE_2PM, phone="6145550102")
    assert a["code"] == b["code"] == "BOOKED"
    assert {a["facts"]["crew"], b["facts"]["crew"]} == {"crew-a", "crew-b"}

    c = book(db, "call_3", TUE_2PM, phone="6145550103")
    assert not c["ok"] and c["code"] == "SLOT_TAKEN"
    alts = c["facts"]["alternatives"]
    assert len(alts) == 2 and TUE_2PM not in [x["slot_id"] for x in alts]
    assert c["say"].startswith("That time was just taken. I have Tuesday, December 22nd, between ")
    assert len(confirmed(db)) == 2

    # The full window is no longer offered.
    r = db.execute("SELECT ops.get_open_slots(%s, '2026-12-22', 5, %s) AS r", (TENANT, NOW)).fetchone()["r"]
    assert TUE_2PM not in [s["slot_id"] for s in r["facts"]["slots"]]


def test_twenty_callers_race_for_one_window(db):
    """Two crews, twenty callers, the same window, all at once. Exactly two get it."""
    def one(i):
        with connect() as c:
            return book(c, f"call_{i}", TUE_2PM, phone=f"61455501{i:02d}")

    with ThreadPoolExecutor(max_workers=20) as pool:
        results = list(pool.map(one, range(20)))

    codes = sorted(r["code"] for r in results)
    assert codes == ["BOOKED"] * 2 + ["SLOT_TAKEN"] * 18
    rows = confirmed(db)
    assert len(rows) == 2 and {b["crew_id"] for b in rows} == {"crew-a", "crew-b"}
    # Every caller who lost was offered somewhere else to go in the same answer.
    assert all(len(r["facts"]["alternatives"]) == 2 for r in results if r["code"] == "SLOT_TAKEN")


def test_ten_retries_of_one_booking_at_once(db):
    """The same request delivered ten times in parallel books once and answers the same ten times."""
    def one(_):
        with connect() as c:
            return book(c, "call_1", TUE_2PM)

    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(one, range(10)))

    assert {r["code"] for r in results} == {"BOOKED"}
    assert len({r["facts"]["ref"] for r in results}) == 1
    assert len({r["say"] for r in results}) == 1
    assert len(confirmed(db)) == 1
    assert db.execute("SELECT count(*) AS n FROM ops.outbox").fetchone()["n"] == 2


def test_the_constraint_holds_even_without_the_function(db):
    """A buggy workflow writing straight to the table still cannot double-book a crew."""
    book(db, "call_1", TUE_2PM)
    b = confirmed(db)[0]
    with pytest.raises(psycopg.errors.ExclusionViolation):
        db.execute(
            "INSERT INTO ops.bookings (ref, tenant_id, customer_id, crew_id, during, job_type, zip) "
            "VALUES ('BW9999', %s, %s, %s, tstzrange(%s, %s), 'leak', '43215')",
            (TENANT, b["customer_id"], b["crew_id"],
             b["during"].lower + dt.timedelta(minutes=30), b["during"].upper + dt.timedelta(minutes=30)))


@pytest.mark.parametrize("slot", [
    "2026-12-22T15:00",      # not on a window boundary
    "2026-12-21T10:00",      # inside the two-hour lead time
    "2026-12-20T10:00",      # yesterday, and a Sunday
    "2026-12-27T10:00",      # closed on Sunday
    "2026-12-25T10:00",      # closed for Christmas Day, though it is a Friday
    "2027-01-01T10:00",      # closed for New Year's Day
    "2027-01-20T10:00",      # past the two-week horizon
    "next tuesday",          # not a slot id at all
])
def test_bad_slots_are_refused_with_alternatives(db, slot):
    r = book(db, "call_1", slot)
    assert not r["ok"] and r["code"] == "SLOT_NOT_AVAILABLE"
    assert len(r["facts"]["alternatives"]) == 2
    assert confirmed(db) == []


def test_out_of_area_books_nothing(db):
    r = book(db, "call_1", TUE_2PM, zip_code="90210")
    assert not r["ok"] and r["code"] == "OUT_OF_AREA"
    assert confirmed(db) == []
    assert db.execute("SELECT count(*) AS n FROM ops.customers").fetchone()["n"] == 0


def test_a_refusal_can_be_retried_with_better_input(db):
    r = book(db, "call_1", TUE_2PM, phone="555-0142")          # no area code
    assert r["code"] == "NEED_PHONE"
    r = book(db, "call_1", TUE_2PM, address="  ")
    assert r["code"] == "NEED_ADDRESS"
    r = book(db, "call_1", TUE_2PM)
    assert r["code"] == "BOOKED" and "replayed" not in r


def test_a_calendar_block_takes_the_window_away(db):
    db.execute(
        "INSERT INTO ops.busy_blocks (tenant_id, crew_id, during, external_id) "
        "VALUES (%s, NULL, tstzrange('2026-12-22 19:00+00', '2026-12-22 21:00+00'), 'evt_1')", (TENANT,))
    r = book(db, "call_1", TUE_2PM)
    assert r["code"] == "SLOT_TAKEN" and confirmed(db) == []

    db.execute("UPDATE ops.busy_blocks SET crew_id = 'crew-a'")
    r = book(db, "call_2", TUE_2PM)
    assert r["code"] == "BOOKED" and r["facts"]["crew"] == "crew-b"


# ------------------------------------------------------------------ changing and cancelling

def move(conn, call_id, ref, slot_id, phone="614-555-0142"):
    return conn.execute("SELECT ops.reschedule_visit(%s, %s, %s, %s, %s, %s) AS r",
                        (TENANT, call_id, ref, phone, slot_id, NOW)).fetchone()["r"]


def cancel(conn, call_id, ref, phone="614-555-0142"):
    return conn.execute("SELECT ops.cancel_visit(%s, %s, %s, %s) AS r", (TENANT, call_id, ref, phone)).fetchone()["r"]


def test_reschedule_moves_the_visit(db):
    book(db, "call_1", TUE_2PM)
    r = move(db, "call_2", "b w 1 0 4 2", WED_10AM)       # the reference as a caller would say it
    assert r["ok"] and r["code"] == "RESCHEDULED"
    assert r["say"] == ("I've moved your visit to Wednesday, December 23rd, between 10 am and 12 pm. "
                        "Your reference is still B W 1 0 4 2.")
    rows = confirmed(db)
    assert len(rows) == 1 and rows[0]["ref"] == "BW1042"
    assert rows[0]["during"].lower == dt.datetime(2026, 12, 23, 15, 0, tzinfo=dt.timezone.utc)
    assert db.execute("SELECT count(*) AS n FROM ops.outbox").fetchone()["n"] == 4

    again = move(db, "call_2", "BW1042", WED_10AM)
    assert again["replayed"] is True and again["say"] == r["say"]
    assert move(db, "call_3", "BW1042", WED_10AM)["code"] == "UNCHANGED"


def test_reschedule_into_a_full_window_leaves_the_visit_alone(db):
    book(db, "call_1", TUE_2PM, phone="6145550101")
    book(db, "call_2", TUE_4PM, phone="6145550102")
    book(db, "call_3", TUE_4PM, phone="6145550103")
    r = move(db, "call_4", "BW1042", TUE_4PM, phone="6145550101")
    assert not r["ok"] and r["code"] == "SLOT_TAKEN"
    assert "still where it was" in r["say"]
    b = db.execute("SELECT during FROM ops.bookings WHERE ref = 'BW1042'").fetchone()
    assert b["during"].lower == dt.datetime(2026, 12, 22, 19, 0, tzinfo=dt.timezone.utc)


def test_only_the_phone_that_booked_can_change_or_cancel(db):
    book(db, "call_1", TUE_2PM)
    assert move(db, "call_2", "BW1042", WED_10AM, phone="614-555-0199")["code"] == "NOT_FOUND"
    assert cancel(db, "call_2", "BW1042", phone="614-555-0199")["code"] == "NOT_FOUND"
    assert cancel(db, "call_2", "BW0000")["code"] == "NOT_FOUND"
    assert len(confirmed(db)) == 1


def test_cancel_frees_the_window_and_is_repeatable(db):
    book(db, "call_1", TUE_2PM, phone="6145550101")
    book(db, "call_2", TUE_2PM, phone="6145550102")
    r = cancel(db, "call_3", "BW1042", phone="6145550101")
    assert r["ok"] and r["code"] == "CANCELLED"
    assert r["say"] == "Your visit on Tuesday, December 22nd, between 2 and 4 pm is cancelled."
    assert cancel(db, "call_3", "BW1042", phone="6145550101")["say"] == r["say"]

    actions = db.execute("SELECT kind, action FROM ops.outbox WHERE booking_id = 1 ORDER BY id").fetchall()
    assert {"kind": "calendar", "action": "delete"} in actions
    assert len([a for a in actions if a["action"] == "delete"]) == 1      # the second cancel queued nothing

    assert book(db, "call_4", TUE_2PM, phone="6145550104")["code"] == "BOOKED"


def test_find_booking(db):
    find = lambda phone: db.execute("SELECT ops.find_booking(%s, %s, %s) AS r", (TENANT, phone, NOW)).fetchone()["r"]
    assert find("614-555-0142")["code"] == "NONE"
    book(db, "call_1", TUE_2PM)
    r = find("+1 (614) 555-0142")
    assert r["code"] == "FOUND"
    assert r["say"] == "I see a visit on Tuesday, December 22nd, between 2 and 4 pm, reference B W 1 0 4 2."
    assert find("614-555-0199")["code"] == "NONE"
    assert find("0142")["code"] == "NEED_PHONE"


# ------------------------------------------------------------------ call-backs

def test_callback_promise_has_a_deadline(db):
    cb = lambda call, kind, urgency: db.execute(
        "SELECT ops.create_callback(%s, %s, %s, %s, %s) AS r", (TENANT, call, kind, "burst pipe in basement", urgency)).fetchone()["r"]
    urgent = cb("call_1", "page_on_call", "urgent")
    assert urgent["code"] == "PAGED"
    assert urgent["say"] == "I've paged the on-call technician. Someone will call you back within 15 minutes."
    assert cb("call_1", "page_on_call", "urgent")["replayed"] is True

    normal = cb("call_2", "take_message", "normal")
    assert normal["say"] == "I've taken a message. Someone will call you back within 2 hours."

    tasks = db.execute("SELECT urgency, due_at - created_at AS due_in FROM ops.tasks ORDER BY id").fetchall()
    assert [(t["urgency"], t["due_in"]) for t in tasks] == [
        ("urgent", dt.timedelta(minutes=15)), ("normal", dt.timedelta(minutes=120))]


# ------------------------------------------------------------------ who may write what

def test_the_checker_cannot_change_what_it_checks(db):
    book(db, "call_1", TUE_2PM)
    with connect() as c:
        c.execute("SET ROLE ledger_ro")
        assert c.execute("SELECT count(*) AS n FROM ops.bookings").fetchone()["n"] == 1
        for stmt in ("UPDATE ops.bookings SET status = 'cancelled'",
                     "DELETE FROM ops.bookings",
                     "INSERT INTO ops.tasks (tenant_id, kind, summary, due_at) VALUES ('brasswick', 'x', 'x', now())"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                c.execute(stmt)
        c.execute("INSERT INTO ledger.heartbeats (source) VALUES ('test')")
        c.execute("DELETE FROM ledger.heartbeats WHERE source = 'test'")


def test_the_front_desk_cannot_write_verdicts(db):
    with connect() as c:
        c.execute("SET ROLE n8n_rw")
        assert book(c, "call_1", TUE_2PM)["code"] == "BOOKED"
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute("INSERT INTO ledger.verdicts (call_id, verdict) VALUES ('call_1', 'kept')")
        assert c.execute("SELECT count(*) AS n FROM ledger.verdicts").fetchone()["n"] == 0
