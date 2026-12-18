"""Said versus did. Each test plays a call, sometimes with a fault, then lets the checker and
the repair function do their work. The checker runs as its own read-only database role."""
import asyncio
import json

import psycopg
import pytest
from psycopg.rows import dict_row

import test_ledger_service  # noqa: F401  (puts ledger/ on the import path)
from app import reconcile
from conftest import DB_URL, NOW, TENANT, confirmed
from test_dispatch import BOOK_ARGS, SLOT, call, dispatch

LEDGER_URL = DB_URL + "?options=-c%20role%3Dledger_ro"


@pytest.fixture()
def clean(db):
    db.execute("TRUNCATE ledger.verdicts, ledger.evidence, ledger.claims, ledger.reconcile_runs, "
               "ops.incident_events, ops.incidents, ops.security_events RESTART IDENTITY CASCADE")
    return db


def as_checker(fn, *args):
    async def run():
        async with await psycopg.AsyncConnection.connect(LEDGER_URL, autocommit=True, row_factory=dict_row) as c:
            return await fn(c, *args)
    return asyncio.run(run())


def analyzed(db, c, **extraction):
    body = {"event": "call_analyzed", "call": {
        **c, "end_timestamp": c["start_timestamp"] + 90000, "duration_ms": 90000,
        "disconnection_reason": "user_hangup", "call_cost": {"combined_cost": 12.5},
        "latency": {"e2e": {"p50": 900, "p90": 1100}},
        "transcript": "Agent: hello\nUser: hi\n", "transcript_object": [{"role": "agent", "words": [{"word": "hello"}]}],
        "call_analysis": {"custom_analysis_data": extraction, "user_sentiment": "Positive", "call_successful": True}}}
    return db.execute("SELECT ops.call_event(%s::jsonb) AS r", (json.dumps(body),)).fetchone()["r"]


def verdicts(db, call_id):
    return db.execute(
        "SELECT cl.kind, cl.source, v.verdict, v.field FROM ledger.verdicts v JOIN ledger.claims cl ON cl.id = v.claim_id "
        "WHERE v.call_id = %s ORDER BY v.id", (call_id,)).fetchall()


def repair_all(db):
    out = []
    for q in db.execute("SELECT * FROM ops.repair_queue").fetchall():
        out.append(db.execute("SELECT ops.repair(%s, %s, %s, %s, %s, %s::jsonb) AS r",
                              (q["verdict_id"], q["call_id"], q["kind"], q["verdict"], q["field"],
                               json.dumps(q["stated"]))).fetchone()["r"])
    return out


def faulty(call_id, fault):
    return call(call_id, metadata={"tenant": TENANT, "fault": fault})


def test_clean_call_is_kept_and_needs_no_repair(clean):
    c = call("call_clean")
    assert dispatch(clean, "book_visit", BOOK_ARGS, c)["code"] == "BOOKED"
    assert analyzed(clean, c, booking_stated=True, stated_ref="BW1042") == {"stored": True, "duplicate": False}
    assert as_checker(reconcile.sweep) == {"checked": 1, "repaired": 0}
    assert [(v["kind"], v["verdict"]) for v in verdicts(clean, "call_clean")] == [("booked", "kept")]
    assert repair_all(clean) == []
    assert as_checker(reconcile.sweep) == {"checked": 0, "repaired": 0}       # checked once, not again


def test_a_call_is_not_checked_until_it_has_finished(clean):
    dispatch(clean, "book_visit", BOOK_ARGS, call("call_live"))
    assert as_checker(reconcile.sweep) == {"checked": 0, "repaired": 0}


def test_lost_booking_is_caught_and_rebooked(clean):
    c = faulty("call_lost", "lost_booking")
    r = dispatch(clean, "book_visit", BOOK_ARGS, c)
    assert r["code"] == "BOOKED" and "You're booked" in r["say"]             # the caller hears a confirmation
    assert confirmed(clean) == []                                             # and nothing is there
    analyzed(clean, c, booking_stated=True, stated_ref="BW1042")
    as_checker(reconcile.sweep)
    assert [(v["kind"], v["verdict"]) for v in verdicts(clean, "call_lost")] == [("booked", "broken")]

    done = repair_all(clean)
    assert done[0]["outcome"] == "rebooked" and done[0]["status"] == "repaired"
    b = confirmed(clean)
    assert len(b) == 1 and b[0]["ref"] == "BW1042"
    steps = [s["step"] for s in clean.execute("SELECT step FROM ops.incident_events ORDER BY id").fetchall()]
    assert steps == ["detected", "rebooked", "read_back"]
    assert clean.execute("SELECT injected FROM ops.incidents").fetchone()["injected"] is True

    assert as_checker(reconcile.sweep) == {"checked": 0, "repaired": 1}
    assert [v["verdict"] for v in verdicts(clean, "call_lost")] == ["broken", "repaired"]
    assert as_checker(reconcile.sweep) == {"checked": 0, "repaired": 0}


def test_lost_booking_when_the_time_is_gone_goes_to_a_person(clean):
    c = faulty("call_lost2", "lost_booking")
    dispatch(clean, "book_visit", BOOK_ARGS, c)
    for i in (1, 2):                                                           # both crews taken meanwhile
        assert dispatch(clean, "book_visit", {**BOOK_ARGS, "phone": f"614-555-020{i}"}, call(f"other_{i}"))["code"] == "BOOKED"
    analyzed(clean, c, booking_stated=True)
    as_checker(reconcile.sweep)
    done = [d for d in repair_all(clean)]
    assert done[0]["outcome"] == "needs_person" and done[0]["status"] == "open"
    task = clean.execute("SELECT kind, urgency FROM ops.tasks WHERE call_id = 'call_lost2'").fetchone()
    assert (task["kind"], task["urgency"]) == ("broken_promise", "urgent")
    assert as_checker(reconcile.sweep)["repaired"] == 0                        # not reported as fixed
    assert len(confirmed(clean)) == 2


def test_wrong_time_is_caught_and_moved_back(clean):
    c = faulty("call_wrong", "wrong_time")
    r = dispatch(clean, "book_visit", BOOK_ARGS, c)
    said_start = r["facts"]["start"]
    stored = confirmed(clean)[0]
    assert stored["during"].lower.isoformat() != said_start                    # stored somewhere else
    analyzed(clean, c, booking_stated=True, stated_ref="BW1042")
    as_checker(reconcile.sweep)
    v = verdicts(clean, "call_wrong")
    assert [(x["verdict"], x["field"]) for x in v] == [("mismatch", "start")]
    assert repair_all(clean)[0]["outcome"] == "moved_back"
    assert confirmed(clean)[0]["during"].lower == NOW.fromisoformat(said_start)
    assert as_checker(reconcile.sweep)["repaired"] == 1


def test_lost_reply_is_an_unreported_booking_and_a_person_is_asked(clean):
    c = faulty("call_reply", "lost_reply")
    r = dispatch(clean, "book_visit", BOOK_ARGS, c)
    assert (r["ok"], r["code"]) == (False, "ERROR") and r["facts"] == {}
    assert len(confirmed(clean)) == 1                                          # it was booked all the same
    assert dispatch(clean, "take_message", {"summary": "could not confirm, call back"}, c)["code"] == "MESSAGE_TAKEN"
    analyzed(clean, c, booking_stated=False, callback_promised=True)
    as_checker(reconcile.sweep)
    got = {(v["kind"], v["verdict"]) for v in verdicts(clean, "call_reply")}
    assert got == {("callback", "kept"), ("booked", "unreported_action")}
    done = repair_all(clean)
    assert done[0]["outcome"] == "handed_to_person" and done[0]["status"] == "closed"
    kinds = [t["kind"] for t in clean.execute("SELECT kind FROM ops.tasks ORDER BY id").fetchall()]
    assert kinds == ["message", "confirm_with_customer"]


def test_tool_down_means_nothing_is_promised(clean):
    c = faulty("call_down", "tool_down")
    r = dispatch(clean, "book_visit", BOOK_ARGS, c)
    assert (r["ok"], r["code"]) == (False, "ERROR") and confirmed(clean) == []
    dispatch(clean, "take_message", {"summary": "call back"}, c)
    analyzed(clean, c, booking_stated=False, callback_promised=True)
    as_checker(reconcile.sweep)
    assert [(v["kind"], v["verdict"]) for v in verdicts(clean, "call_down")] == [("callback", "kept")]
    assert repair_all(clean) == []


def test_agent_says_booked_with_no_tool_behind_it(clean):
    c = call("call_made_up")
    dispatch(clean, "check_service_area", {"zip": "43215"}, c)
    analyzed(clean, c, booking_stated=True, stated_ref="BW9999", stated_start="Tuesday at 2")
    as_checker(reconcile.sweep)
    v = verdicts(clean, "call_made_up")
    assert [(x["kind"], x["source"], x["verdict"]) for x in v] == [("booked", "extraction", "broken")]
    assert repair_all(clean)[0]["outcome"] == "needs_person"


def test_booked_then_cancelled_on_one_call_is_one_kept_promise(clean):
    c = call("call_both")
    ref = dispatch(clean, "book_visit", BOOK_ARGS, c)["facts"]["ref"]
    assert dispatch(clean, "cancel_visit", {"ref": ref, "phone": BOOK_ARGS["phone"]}, c)["code"] == "CANCELLED"
    analyzed(clean, c, booking_stated=True, change_or_cancel_stated="cancelled")
    as_checker(reconcile.sweep)
    assert [(v["kind"], v["verdict"]) for v in verdicts(clean, "call_both")] == [("cancelled", "kept")]


def test_reference_read_out_wrong_is_a_mismatch(clean):
    c = call("call_ref")
    dispatch(clean, "book_visit", BOOK_ARGS, c)
    analyzed(clean, c, booking_stated=True, stated_ref="B W 1 0 4 7")
    as_checker(reconcile.sweep)
    v = verdicts(clean, "call_ref")[0]
    assert (v["verdict"], v["field"]) == ("mismatch", "ref")
    assert repair_all(clean)[0]["outcome"] in ("moved_back", "handed_to_person")


def test_price_not_on_the_list(clean):
    for cid, amount, want in [("call_p1", 89, "kept"), ("call_p2", 75, "broken")]:
        c = call(cid)
        dispatch(clean, "check_service_area", {"zip": "43215"}, c)
        analyzed(clean, c, price_quoted=amount)
        as_checker(reconcile.sweep)
        assert [(v["kind"], v["verdict"]) for v in verdicts(clean, cid)] == [("price", want)]


def test_repair_twice_does_one_thing(clean):
    c = faulty("call_twice", "lost_booking")
    dispatch(clean, "book_visit", BOOK_ARGS, c)
    analyzed(clean, c, booking_stated=True)
    as_checker(reconcile.sweep)
    q = clean.execute("SELECT * FROM ops.repair_queue").fetchone()
    args = (q["verdict_id"], q["call_id"], q["kind"], q["verdict"], q["field"], json.dumps(q["stated"]))
    first = clean.execute("SELECT ops.repair(%s, %s, %s, %s, %s, %s::jsonb) AS r", args).fetchone()["r"]
    again = clean.execute("SELECT ops.repair(%s, %s, %s, %s, %s, %s::jsonb) AS r", args).fetchone()["r"]
    assert first["repeat"] is False and again["repeat"] is True and again["incident_id"] == first["incident_id"]
    assert clean.execute("SELECT count(*) AS n FROM ops.incidents").fetchone()["n"] == 1
    assert len(confirmed(clean)) == 1


def test_faults_need_a_tenant_that_allows_them(clean):
    clean.execute("UPDATE ops.tenants SET chaos = false WHERE id = %s", (TENANT,))
    try:
        dispatch(clean, "book_visit", BOOK_ARGS, faulty("call_nochaos", "lost_booking"))
        assert len(confirmed(clean)) == 1
        assert clean.execute("SELECT origin, fault FROM ops.calls WHERE call_id = 'call_nochaos'").fetchone() == \
            {"origin": "organic", "fault": None}
    finally:
        clean.execute("UPDATE ops.tenants SET chaos = true WHERE id = %s", (TENANT,))
    dispatch(clean, "book_visit", {**BOOK_ARGS, "slot_id": "2026-12-22T16:00"}, faulty("call_madeup", "delete_everything"))
    assert len(confirmed(clean)) == 2


def test_call_event_is_stored_once_and_fills_in_the_call(clean):
    c = call("call_ev")
    dispatch(clean, "check_service_area", {"zip": "43215"}, c)
    assert analyzed(clean, c, call_outcome="price_only") == {"stored": True, "duplicate": False}
    assert analyzed(clean, c, call_outcome="price_only") == {"stored": False, "duplicate": True}
    row = clean.execute("SELECT * FROM ops.calls WHERE call_id = 'call_ev'").fetchone()
    assert row["duration_ms"] == 90000 and float(row["cost_cents"]) == 12.5
    assert row["disconnection_reason"] == "user_hangup" and row["latency"]["e2e"]["p50"] == 900
    assert row["extraction"]["call_outcome"] == "price_only" and row["ended_at"] is not None
    payload = clean.execute("SELECT payload FROM ops.call_events").fetchone()["payload"]
    assert "transcript_object" not in payload and "transcript" not in payload      # nothing the caller said


def test_event_for_an_unknown_company_is_refused(clean):
    r = analyzed(clean, call("call_x", tenant="nobody"))
    assert r == {"stored": False, "duplicate": False}
    assert clean.execute("SELECT kind FROM ops.security_events").fetchone()["kind"] == "event_without_context"
