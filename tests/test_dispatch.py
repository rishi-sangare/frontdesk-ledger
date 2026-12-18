"""The dispatcher is the only function n8n calls for a tool. These tests are the contract."""
import json

from conftest import NOW, TENANT, confirmed

SLOT = "2026-12-22T14:00"


def call(call_id="call_web_1", tenant=TENANT, **extra):
    c = {"call_id": call_id, "call_type": "web_call", "start_timestamp": 1797861600000,
         "metadata": {"tenant": tenant}, "retell_llm_dynamic_variables": {"build_hash": "abc123"}}
    c.update(extra)
    return c


def dispatch(db, tool, args, c=None):
    return db.execute(
        "SELECT ops.tool_dispatch(%s::jsonb, %s, %s::jsonb, %s) AS r",
        (json.dumps(c or call()), tool, json.dumps(args), NOW)).fetchone()["r"]


BOOK_ARGS = {"slot_id": SLOT, "name": "Dana Whitfield", "phone": "614-555-0142",
             "address": "118 Larch Street", "zip": "43215", "issue": "leak under the sink",
             "job_type": "leak"}


def test_every_answer_has_the_four_fields(db):
    for tool, args in [("check_service_area", {"zip": "43215"}), ("get_open_slots", {}),
                       ("book_visit", BOOK_ARGS), ("find_booking", {"phone": "614-555-0142"}),
                       ("take_message", {"summary": "wants a quote"}), ("nope", {})]:
        r = dispatch(db, tool, args)
        assert set(r) == {"ok", "code", "say", "facts"}, tool
        assert isinstance(r["say"], str) and r["say"], tool


def test_full_call_books_and_logs(db):
    assert dispatch(db, "check_service_area", {"zip": "43215"})["ok"] is True
    slots = dispatch(db, "get_open_slots", {"day_hint": "2026-12-22"})
    assert slots["ok"] is True
    r = dispatch(db, "book_visit", BOOK_ARGS)
    assert r["code"] == "BOOKED" and "B W 1 0 4 2" in r["say"]
    assert len(confirmed(db)) == 1

    row = db.execute("SELECT * FROM ops.calls").fetchall()
    assert len(row) == 1 and row[0]["channel"] == "web" and row[0]["build_hash"] == "abc123"
    assert row[0]["origin"] == "organic" and row[0]["started_at"] is not None

    log = db.execute("SELECT tool, result_code, ok, ms FROM ops.tool_calls ORDER BY id").fetchall()
    assert [x["tool"] for x in log] == ["check_service_area", "get_open_slots", "book_visit"]
    assert log[-1]["result_code"] == "BOOKED" and log[-1]["ms"] is not None


def test_retry_of_the_same_booking_gives_the_same_answer(db):
    first = dispatch(db, "book_visit", BOOK_ARGS)
    again = dispatch(db, "book_visit", BOOK_ARGS)
    assert again.pop("replayed") is True      # the stored answer, marked as a repeat
    assert again == first
    assert len(confirmed(db)) == 1


def test_missing_argument_is_a_sentence_not_an_error(db):
    r = dispatch(db, "check_service_area", {})
    assert (r["ok"], r["code"]) == (False, "MISSING_ARGUMENT")
    assert r["say"] == "I still need the ZIP code."
    assert r["facts"]["missing"] == ["zip"]
    r = dispatch(db, "reschedule_visit", {"ref": "BW1042"})
    assert r["facts"]["missing"] == ["phone", "slot_id"]


def test_book_without_phone_asks_for_it(db):
    r = dispatch(db, "book_visit", {**BOOK_ARGS, "phone": ""})
    assert (r["ok"], r["code"]) == (False, "NEED_PHONE")
    assert confirmed(db) == []


def test_arguments_that_are_not_an_object_do_not_crash(db):
    for bad in ["hello", [1, 2], None, 5]:
        r = dispatch(db, "check_service_area", bad)
        assert r["code"] == "MISSING_ARGUMENT"


def test_unknown_tool(db):
    r = dispatch(db, "drop_everything", {"x": 1})
    assert (r["ok"], r["code"]) == (False, "UNKNOWN_TOOL")
    assert db.execute("SELECT result_code FROM ops.tool_calls").fetchone()["result_code"] == "UNKNOWN_TOOL"


def test_call_without_tenant_or_id_is_refused_and_recorded(db):
    db.execute("TRUNCATE ops.security_events")
    for c in [call(tenant="not-a-tenant"), {"call_type": "web_call", "metadata": {"tenant": TENANT}},
              call(metadata={})]:
        r = dispatch(db, "book_visit", BOOK_ARGS, c)
        assert (r["ok"], r["code"]) == (False, "BAD_CALL")
    assert confirmed(db) == []
    assert db.execute("SELECT count(*) AS n FROM ops.security_events").fetchone()["n"] == 3


def test_tenant_comes_from_the_call_not_the_arguments(db):
    r = dispatch(db, "check_service_area", {"zip": "43215", "tenant": "someone-else", "tenant_id": "x"})
    assert r["ok"] is True


def test_a_crash_inside_a_tool_becomes_a_callback_and_a_task(db):
    # Break one tool on purpose, inside a transaction that is rolled back afterwards.
    db.execute("BEGIN")
    try:
        db.execute("""
            CREATE OR REPLACE FUNCTION ops.check_service_area(p_tenant text, p_zip text) RETURNS jsonb
            LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'secret internal detail'; END $$""")
        r = dispatch(db, "check_service_area", {"zip": "43215"})
        assert (r["ok"], r["code"]) == (False, "ERROR")
        assert "secret" not in json.dumps(r)
        assert "call you back" in r["say"]
        task = db.execute("SELECT kind, summary FROM ops.tasks").fetchone()
        assert task["kind"] == "tool_error" and "check_service_area" in task["summary"]
        assert db.execute("SELECT result_code FROM ops.tool_calls").fetchone()["result_code"] == "ERROR"
    finally:
        db.execute("ROLLBACK")


def test_page_and_message(db):
    r = dispatch(db, "page_on_call", {"summary": "burst pipe at 118 Larch Street, 614-555-0142"})
    assert r["code"] == "PAGED"
    r = dispatch(db, "take_message", {"summary": "wants a quote, 614-555-0142"})
    assert r["code"] == "MESSAGE_TAKEN"
    kinds = [t["kind"] for t in db.execute("SELECT kind FROM ops.tasks ORDER BY id").fetchall()]
    assert kinds == ["page", "message"]


def test_simulated_calls_are_marked(db):
    dispatch(db, "get_open_slots", {}, call(metadata={"tenant": TENANT, "origin": "simulated"}))
    assert db.execute("SELECT origin FROM ops.calls").fetchone()["origin"] == "simulated"


def test_signature_memory(db):
    db.execute("TRUNCATE ops.seen_signatures, ops.security_events")
    q = "SELECT ops.signature_result(%s, %s, %s, %s::jsonb) AS r"
    assert db.execute(q, (True, "d" * 64, None, "{}")).fetchone()["r"] == {"replay": False}
    assert db.execute(q, (True, "d" * 64, None, "{}")).fetchone()["r"] == {"replay": True}
    assert db.execute(q, (False, None, "stale", '{"path": "retell/tool/x"}')).fetchone()["r"] == {"replay": False}
    ev = db.execute("SELECT kind, detail FROM ops.security_events").fetchone()
    assert ev["kind"] == "bad_signature" and ev["detail"] == {"reason": "stale", "path": "retell/tool/x"}
