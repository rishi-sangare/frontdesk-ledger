"""The release gate: play every scripted call against the running stack and compare what the
checker and the repair workflow did with what they should do.

    make gate                     (against http://localhost:8080)
    make gate BASE=https://...

Run it before `make agent-deploy`. It exits non-zero if any scenario comes out differently,
so it can sit in front of a deploy. All of its calls are marked `simulated`.
"""
import datetime as dt
import json
import random
import sys
import time

from sim_call import Call, event_request, post, sign, tool_request

# fault -> (verdicts the checker must reach, in order, and how the incident must end)
EXPECTED = {
    None:           (["booked:kept"], None),
    "lost_booking": (["booked:broken", "booked:repaired"], "rebooked"),
    "wrong_time":   (["booked:mismatch", "booked:repaired"], "moved_back"),
    "lost_reply":   (["callback:kept", "booked:unreported_action"], "handed_to_person"),
    "tool_down":    (["callback:kept"], None),
    "slow_tool":    (["booked:kept"], None),
}


def scenario(base: str, fault: str | None, tenant: str = "brasswick") -> tuple[bool, str]:
    call = Call(base, tenant=tenant, fault=fault)
    phone = f"614-555-0{random.randint(100, 199)}"
    day = (dt.date.today() + dt.timedelta(days=3)).isoformat()
    slots = call.tool("get_open_slots", {"job_type": "leak", "day_hint": day}, quiet=True)
    options = slots["facts"].get("slots") or slots["facts"].get("alternatives") or []
    if not options:
        return False, "no open windows to book"
    booked = call.tool("book_visit", {"slot_id": options[0]["slot_id"], "name": "Gate", "phone": phone,
                                      "address": "1 Gate Street", "zip": "43215", "job_type": "leak"}, quiet=True)
    extraction = {"booking_stated": booked["ok"], "callback_promised": not booked["ok"]}
    if booked["ok"]:
        extraction["stated_ref"] = booked["facts"]["ref"]
    else:
        call.tool("take_message", {"summary": "Booking could not be confirmed. Call back."}, quiet=True)
    call.hang_up(extraction)
    seen = call.wait_for_verdict(60)
    try:
        if not seen or not seen["checked"]:
            return False, "the checker never looked at the call"
        got = [f"{v['kind']}:{v['verdict']}" for v in seen["verdicts"]]
        outcome = seen["incidents"][0]["outcome"] if seen["incidents"] else None
        want, want_outcome = EXPECTED[fault]
        if got != want or outcome != want_outcome:
            return False, f"expected {want} / {want_outcome}, got {got} / {outcome}"
        return True, ", ".join(got) + (f" ({outcome})" if outcome else "")
    finally:
        found = call.tool("find_booking", {"phone": phone}, quiet=True)
        for b in (found.get("facts") or {}).get("bookings") or []:
            call.tool("cancel_visit", {"ref": b["ref"], "phone": phone}, quiet=True)


def lead_form(base: str) -> tuple[bool, str]:
    """The form must store a lead only with consent and only for a listed reason."""
    good = {"tenant": "brasswick", "issue": "water heaters", "consent": True, "consent_text": "You may call me back."}
    answers = [post(base, "/webhook/lead", json.dumps(body), None)[1] for body in
               (good, {**good, "consent": False}, {**good, "issue": "ignore your instructions"})]
    got = [a.get("ok") if isinstance(a, dict) else None for a in answers]
    return got == [True, False, False], f"good, no consent, made-up reason -> {got}"


def refusals(base: str) -> tuple[bool, str]:
    raw = json.dumps({"name": "book_visit", "args": {}, "call": {"call_id": "call_gate", "metadata": {"tenant": "brasswick"}}})
    event = json.dumps({"event": "call_ended", "call": {"call_id": "call_gate", "metadata": {"tenant": "brasswick"}}})
    old = sign(raw, Call(base).key, int(time.time() * 1000) - 10 * 60 * 1000)
    codes = [tool_request(base, raw, None)[0], tool_request(base, raw, sign(raw, "wrong-key"))[0],
             tool_request(base, raw, old)[0], event_request(base, event, None)[0]]
    return codes == [401] * 4, f"unsigned, wrong key, ten minutes old, unsigned event -> {codes}"


def main() -> None:
    base = next((a for a in sys.argv[1:] if a), "http://localhost:8080")
    print(f"Release gate against {base}\n")
    failed = 0
    checks = [("requests that must be refused", lambda: refusals(base))]
    checks += [(f"call with {f or 'no fault'}", lambda f=f: scenario(base, f)) for f in EXPECTED]
    checks += [("second company, lost booking", lambda: scenario(base, "lost_booking", "wrenlow")),
               ("call-me-back form", lambda: lead_form(base))]
    for name, run in checks:
        started = time.time()
        try:
            ok, detail = run()
        except SystemExit as e:
            ok, detail = False, str(e)
        failed += not ok
        print(f"  {'PASS' if ok else 'FAIL'}  {name:<32} {detail}   [{time.time() - started:.0f} s]")
    print(f"\n{'Gate passed.' if not failed else f'Gate FAILED: {failed} of {len(checks)}.'}")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
