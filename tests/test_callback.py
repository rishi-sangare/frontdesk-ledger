"""A caller who asks to be called back later: the time they ask for, the default when they give
none, the office's hours, the check afterwards, and the hang-up before a time was saved."""
import datetime as dt
import json

from conftest import NOW
from test_checker import analyzed, as_checker, clean, repair_all, verdicts  # noqa: F401  (clean is a fixture)
from test_dispatch import call, dispatch

from app import reconcile

UTC = dt.timezone.utc


def tasks(db):
    return db.execute("SELECT id, kind, due_at, summary FROM ops.tasks ORDER BY id").fetchall()


def ask(db, when, now=NOW, c=None):
    return db.execute("SELECT ops.tool_dispatch(%s::jsonb, 'request_callback', %s::jsonb, %s) AS r",
                      (json.dumps(c or call()), json.dumps({"when": when, "summary": "leak, 614-555-0142"}), now)
                      ).fetchone()["r"]


def test_the_time_the_caller_asks_for_is_saved_and_read_back(db):
    r = ask(db, "2026-12-21 16:15")                                  # Monday, 4:15 pm in Columbus
    assert (r["ok"], r["code"]) == (True, "CALLBACK_SET")
    assert r["say"] == "Got it. Someone from the office will call you back on Monday, December 21st, at 4:15 pm."
    assert r["facts"]["time_given"] is True
    [t] = tasks(db)
    assert t["kind"] == "callback_request" and t["due_at"] == dt.datetime(2026, 12, 21, 21, 15, tzinfo=UTC)


def test_no_time_given_means_the_default_delay(db):
    r = ask(db, "")
    assert r["say"] == "No problem. Someone from the office will call you back on Monday, December 21st, at 9:30 am."
    assert r["facts"]["time_given"] is False
    assert tasks(db)[0]["due_at"] == NOW + dt.timedelta(minutes=30)


def test_the_default_moves_to_the_next_opening_time(db):
    late = dt.datetime(2026, 12, 21, 22, 50, tzinfo=UTC)            # Monday 5:50 pm; +30 min is after closing
    r = ask(db, "", now=late)
    assert r["say"].endswith("on Tuesday, December 22nd, at 8 am.")


def test_asking_again_moves_it_and_a_retry_changes_nothing(db):
    ask(db, "2026-12-21 16:15")
    ask(db, "2026-12-21 16:15")                                       # the same request delivered twice
    ask(db, "2026-12-22 10:00")                                       # "actually, tomorrow at ten"
    [t] = tasks(db)
    assert t["due_at"] == dt.datetime(2026, 12, 22, 15, 0, tzinfo=UTC)


def test_times_the_office_cannot_keep_are_refused_and_nothing_is_saved(db):
    assert ask(db, "2026-12-27 10:00")["code"] == "OFFICE_CLOSED"     # a Sunday
    assert "It's open Monday to Friday 8 am to 6 pm" in ask(db, "2026-12-27 10:00")["say"]
    assert ask(db, "2026-12-25 10:00")["code"] == "OFFICE_CLOSED"     # Christmas Day
    assert ask(db, "2026-12-21 07:00")["code"] == "TIME_PASSED"
    assert ask(db, "2027-02-01 10:00")["code"] == "TOO_FAR"
    assert ask(db, "after lunch")["code"] == "BAD_TIME"
    assert all(ask(db, w)["ok"] is False for w in ("2026-12-27 10:00", "2026-12-21 07:00"))
    assert tasks(db) == []


def test_a_saved_call_back_is_checked_and_kept(clean):
    c = call("call_cb_kept")
    ask(clean, "2026-12-21 16:15", c=c)
    analyzed(clean, c, booking_stated=False, callback_requested=True, callback_promised=True, real_job=True)
    as_checker(reconcile.sweep)
    assert [(v["kind"], v["verdict"]) for v in verdicts(clean, "call_cb_kept")] == [("callback", "kept")]
    assert repair_all(clean) == []


def test_hanging_up_before_a_time_is_saved_still_gets_a_call_back(clean):
    c = call("call_cb_hangup")
    dispatch(clean, "check_service_area", {"zip": "43215"}, c)
    analyzed(clean, c, booking_stated=False, callback_requested=True, callback_time_requested="", real_job=True)
    as_checker(reconcile.sweep)
    assert [(v["kind"], v["source"], v["verdict"]) for v in verdicts(clean, "call_cb_hangup")] == \
        [("callback", "extraction", "broken")]
    [done] = repair_all(clean)
    assert done["outcome"] == "task_created"
    [t] = tasks(clean)
    assert t["kind"] == "callback_request" and "asked to be called back" in t["summary"]
    assert as_checker(reconcile.sweep)["repaired"] == 1               # the checker sees the task itself


def test_no_follow_up_texts_for_a_caller_who_asked_to_be_called_back(clean):
    c = call("call_cb_texts")
    ask(clean, "2026-12-21 16:15", c=c)
    analyzed(clean, c, booking_stated=False, callback_requested=True, real_job=True)
    plan = clean.execute("SELECT ops.followup_start('call_cb_texts') AS p").fetchone()["p"]
    step = clean.execute("SELECT ops.followup_step(%s, 1) AS s", (plan["sequence_id"],)).fetchone()["s"]
    assert step == {"stop": True, "reason": "the caller asked to be called back instead"}
    assert clean.execute("SELECT count(*) AS n FROM ops.messages").fetchone()["n"] == 0
