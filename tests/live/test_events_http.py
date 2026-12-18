"""The events webhook and the whole loop, over HTTP, against the running stack: `make test-live`."""
import json
import sys
import pathlib
import time
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "scripts"))
from sim_call import Call, event_request, sign  # noqa: E402

from test_tools_http import BASE  # noqa: E402


def feed(call_id):
    with urllib.request.urlopen(BASE + "/api/v1/calls?limit=50&origin=simulated", timeout=20) as r:
        return next((c for c in json.loads(r.read())["calls"] if c["call_id"] == call_id), None)


def test_unsigned_event_is_refused():
    raw = json.dumps({"event": "call_ended", "call": {"call_id": "call_x", "metadata": {"tenant": "brasswick"}}})
    assert event_request(BASE, raw, None)[0] == 401
    assert event_request(BASE, raw, sign(raw, "not-the-key"))[0] == 401
    assert feed("call_x") is None


def test_event_is_stored_once_even_when_retried():
    call = Call(BASE)
    call.tool("check_service_area", {"zip": "43215"}, quiet=True)
    first, again = call.event("call_ended", {"duration_ms": 1000}), call.event("call_ended", {"duration_ms": 1000})
    assert (first[0], first[1]["stored"], first[1]["duplicate"]) == (200, True, False)
    assert (again[0], again[1]["stored"], again[1]["duplicate"]) == (200, False, True)
    assert first[1]["start_followup"] is False                        # only the analysis event starts one


def test_event_cannot_change_a_call_it_was_not_signed_for():
    call = Call(BASE)
    call.tool("check_service_area", {"zip": "43215"}, quiet=True)
    raw = json.dumps({"event": "call_ended", "call": {**call.call, "duration_ms": 5}})
    signature = sign(raw, call.key)
    tampered = raw.replace('"duration_ms": 5', '"duration_ms": 9')
    assert event_request(BASE, tampered, signature)[0] == 401
    assert feed(call.call_id)["duration_ms"] is None


def test_lost_booking_is_caught_and_repaired_end_to_end():
    call = Call(BASE, fault="lost_booking")
    slots = call.tool("get_open_slots", {"job_type": "leak"}, quiet=True)
    options = slots["facts"].get("slots") or slots["facts"].get("alternatives")
    phone = "614-555-0%03d" % (int(time.time()) % 1000)
    booked = call.tool("book_visit", {"slot_id": options[0]["slot_id"], "name": "Live Test", "phone": phone,
                                      "address": "1 Test Street", "zip": "43215", "job_type": "leak"}, quiet=True)
    assert booked["code"] == "BOOKED"
    assert call.tool("find_booking", {"phone": phone}, quiet=True)["facts"]["bookings"] == []     # it is gone
    call.hang_up({"booking_stated": True, "stated_ref": booked["facts"]["ref"]})
    seen = call.wait_for_verdict(60)
    try:
        assert [v["verdict"] for v in seen["verdicts"]] == ["broken", "repaired"]
        assert seen["incidents"][0]["outcome"] == "rebooked"
        assert [s["step"] for s in seen["incidents"][0]["steps"]] == ["detected", "rebooked", "read_back"]
        back = call.tool("find_booking", {"phone": phone}, quiet=True)["facts"]["bookings"]
        assert [b["ref"] for b in back] == [booked["facts"]["ref"]]
    finally:
        call.tool("cancel_visit", {"ref": booked["facts"]["ref"], "phone": phone}, quiet=True)
