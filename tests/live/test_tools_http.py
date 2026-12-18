"""The real n8n workflows, over HTTP, with requests signed the way Retell signs them.

Needs the stack running (`make up`, `make workflows`). Run with `make test-live`.
"""
import json
import os
import pathlib
import sys
import time

import psycopg
import pytest
from psycopg.rows import dict_row

ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from sim_call import Call, env_value, sign, signing_key, tool_request  # noqa: E402

BASE = os.environ.get("FDL_BASE_URL", "http://localhost:8080")
SORRY = "I couldn't confirm that just now. I can have someone from the office call you back."


@pytest.fixture(scope="module")
def db():
    url = (f"postgresql://postgres:{env_value('POSTGRES_PASSWORD')}"
           f"@127.0.0.1:{env_value('PG_PORT') or '5433'}/frontdesk")
    with psycopg.connect(url, autocommit=True, row_factory=dict_row) as c:
        yield c
        # Leave nothing behind from these tests.
        sim = "SELECT id FROM ops.bookings WHERE call_id LIKE 'call_sim_%'"
        c.execute(f"DELETE FROM ops.receipts WHERE outbox_id IN (SELECT id FROM ops.outbox WHERE booking_id IN ({sim}))")
        c.execute(f"DELETE FROM ops.outbox WHERE booking_id IN ({sim})")
        c.execute("DELETE FROM ops.bookings WHERE call_id LIKE 'call_sim_%'")
        # incident steps, evidence and verdicts go with their incident or claim
        for t in ("ops.incidents", "ledger.verdicts", "ledger.claims", "ledger.reconcile_runs", "ops.messages", "ops.sequences",
                  "ops.call_events", "ops.booking_attempts", "ops.tool_calls", "ops.tasks", "ops.calls"):
            c.execute(f"DELETE FROM {t} WHERE call_id LIKE 'call_sim_%'")


@pytest.fixture()
def call():
    return Call(BASE)


def events(db, since):
    return db.execute("SELECT detail->>'reason' AS reason FROM ops.security_events "
                      "WHERE kind = 'bad_signature' AND at >= %s ORDER BY id", (since,)).fetchall()


def now(db):
    return db.execute("SELECT now() AS t").fetchone()["t"]


def test_signed_request_gets_the_contract(call):
    r = call.tool("check_service_area", {"zip": "43215"})
    assert set(r) == {"ok", "code", "say", "facts"} and r["ok"] is True


@pytest.mark.parametrize("label,make", [
    ("missing_signature", lambda raw, key: None),
    ("malformed_signature", lambda raw, key: "not-a-signature"),
    ("wrong_digest", lambda raw, key: sign(raw, "some-other-key-entirely")),
    ("wrong_digest", lambda raw, key: sign(raw, "")),                               # empty key
    ("stale_timestamp", lambda raw, key: sign(raw, key, int(time.time() * 1000) - 6 * 60 * 1000)),
    ("stale_timestamp", lambda raw, key: sign(raw, key, int(time.time() * 1000) + 6 * 60 * 1000)),
])
def test_refused(call, db, label, make):
    since = now(db)
    raw = call.body("book_visit", {"slot_id": "2030-01-01T10:00", "name": "X"})
    status, answer = tool_request(BASE, raw, make(raw, call.key))
    assert status == 401 and answer == {"ok": False, "code": "UNAUTHORIZED"}
    assert [e["reason"] for e in events(db, since)] == [label]
    assert db.execute("SELECT count(*) AS n FROM ops.tool_calls WHERE call_id = %s",
                      (call.call["call_id"],)).fetchone()["n"] == 0


def test_body_changed_after_signing_is_refused(call, db):
    raw = call.body("check_service_area", {"zip": "43215"})
    signature = sign(raw, call.key)
    status, _ = tool_request(BASE, raw.replace("43215", "99999"), signature)
    assert status == 401


def test_body_that_is_not_json_is_refused(call):
    # n8n's own parser turns this away (422) before the workflow starts.
    raw = "this is not json"
    status, answer = tool_request(BASE, raw, sign(raw, call.key))
    assert status in (401, 422) and "say" not in json.dumps(answer)


def test_tenant_cannot_be_chosen_by_the_arguments(call, db):
    call.call["metadata"]["tenant"] = "no-such-company"
    raw = call.body("check_service_area", {"zip": "43215", "tenant": "brasswick"})
    status, answer = tool_request(BASE, raw, sign(raw, call.key))
    assert status == 200 and answer["code"] == "BAD_CALL" and answer["say"] == SORRY


def test_unknown_tool_still_answers_with_a_sentence(call):
    raw = call.body("delete_all_bookings", {})
    status, answer = tool_request(BASE, raw, sign(raw, call.key))
    assert status == 200 and (answer["ok"], answer["code"]) == (False, "UNKNOWN_TOOL")


def test_transcript_is_not_stored(call, db):
    call.call["transcript"] = "User: my card number is 4242 SECRETWORD"
    call.tool("take_message", {"summary": "wants a quote"})
    for table in ("calls", "tool_calls", "tasks"):
        rows = db.execute(f"SELECT * FROM ops.{table} WHERE call_id = %s", (call.call["call_id"],)).fetchall()
        assert rows and "SECRETWORD" not in json.dumps(rows, default=str)


def test_the_same_signed_request_twice_books_once(call, db):
    slots = call.tool("get_open_slots", {})
    slot_id = slots["facts"]["slots"][0]["slot_id"]
    raw = call.body("book_visit", {"slot_id": slot_id, "name": "Sim Caller", "phone": "614-555-0199",
                                   "address": "9 Test Row", "zip": "43215", "issue": "test"})
    signature = sign(raw, call.key)
    a = tool_request(BASE, raw, signature)
    b = tool_request(BASE, raw, signature)
    assert a[0] == b[0] == 200 and a[1]["code"] == "BOOKED" and b[1]["facts"]["ref"] == a[1]["facts"]["ref"]
    n = db.execute("SELECT count(*) AS n FROM ops.bookings WHERE call_id = %s",
                   (call.call["call_id"],)).fetchone()["n"]
    assert n == 1
    call.tool("cancel_visit", {"ref": a[1]["facts"]["ref"], "phone": "614-555-0199"})


def test_local_stand_in_key_is_only_used_without_a_real_key():
    key = signing_key()
    assert key and (env_value("RETELL_API_KEY") or key.startswith("local_dev_"))
