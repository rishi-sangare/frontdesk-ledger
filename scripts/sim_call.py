"""Play a scripted call against the tool webhook, signed the way Retell signs.

No voice, no Retell account, no cost: this sends the same HTTP requests the voice agent
would send during a call and prints what the agent would be told to say.

    make sim                          a clean call
    make sim FAULT=lost_booking       the same call with something going wrong
    make sim BASE=https://...         against a public address
    make sim TENANT=wrenlow           the other made-up company

Faults: lost_booking, wrong_time, lost_reply, tool_down, slow_tool.

After the call it sends the same three events Retell sends when a call ends, then waits for
the checker's verdict and for the repair workflow, and prints both.

The call is marked `simulated`, so it never counts as a real call in any number.
"""
import datetime as dt
import hashlib
import hmac
import json
import os
import pathlib
import random
import sys
import time
import urllib.error
import urllib.request
import uuid

ROOT = pathlib.Path(__file__).resolve().parent.parent


def env_value(name: str) -> str:
    if os.environ.get(name):
        return os.environ[name]
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            if line.startswith(name + "="):
                return line.split("=", 1)[1].strip()
    return ""


def signing_key() -> str:
    key = env_value("RETELL_API_KEY") or env_value("LOCAL_SIGNING_KEY")
    if not key:
        raise SystemExit("No signing key. Run `make workflows` first.")
    return key


def sign(raw: str, key: str, timestamp_ms: int | None = None) -> str:
    """Retell's scheme: HMAC-SHA256 over the raw body followed by the millisecond timestamp."""
    ts = int(time.time() * 1000) if timestamp_ms is None else timestamp_ms
    digest = hmac.new(key.encode(), (raw + str(ts)).encode(), hashlib.sha256).hexdigest()
    return f"v={ts},d={digest}"


def post(base: str, path: str, raw: str, signature: str | None) -> tuple[int, dict | str]:
    headers = {"Content-Type": "application/json"}
    if signature is not None:
        headers["X-Retell-Signature"] = signature
    req = urllib.request.Request(base.rstrip("/") + path, data=raw.encode(), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            status, text = r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        status, text = e.code, e.read().decode()
    except urllib.error.URLError as e:
        raise SystemExit(f"Could not reach {base}: {e.reason}")
    try:
        return status, json.loads(text)
    except ValueError:
        return status, text


def tool_request(base: str, raw: str, signature: str | None) -> tuple[int, dict | str]:
    return post(base, "/webhook/retell/tool", raw, signature)


def event_request(base: str, raw: str, signature: str | None) -> tuple[int, dict | str]:
    return post(base, "/webhook/retell/events", raw, signature)


def get_json(base: str, path: str) -> dict:
    with urllib.request.urlopen(base.rstrip("/") + path, timeout=20) as r:
        return json.loads(r.read().decode())


class Call:
    def __init__(self, base: str, tenant: str = "brasswick", key: str | None = None, fault: str | None = None):
        self.base, self.key = base, key or signing_key()
        self.call = {
            "call_id": "call_sim_" + uuid.uuid4().hex[:20], "call_type": "web_call",
            "call_status": "ongoing", "start_timestamp": int(time.time() * 1000),
            "metadata": {"tenant": tenant, "origin": "simulated", **({"fault": fault} if fault else {})},
            "retell_llm_dynamic_variables": {"tenant_id": tenant, "build_hash": "simulator"},
            "transcript": "Agent: Thanks for calling.\nUser: Hi.\n",
        }

    @property
    def call_id(self) -> str:
        return self.call["call_id"]

    def body(self, name: str, args: dict) -> str:
        return json.dumps({"name": name, "args": args, "call": self.call}, separators=(",", ":"))

    def tool(self, name: str, args: dict, quiet: bool = False) -> dict:
        raw = self.body(name, args)
        started = time.perf_counter()
        status, answer = tool_request(self.base, raw, sign(raw, self.key))
        ms = (time.perf_counter() - started) * 1000
        if status != 200 or not isinstance(answer, dict):
            raise SystemExit(f"{name}: HTTP {status}: {answer}")
        if not quiet:
            print(f"  tool  {name}({', '.join(f'{k}={v!r}' for k, v in args.items())})")
            print(f"  agent \"{answer['say']}\"   [{answer['code']}, {ms:.0f} ms]\n")
        return answer

    def event(self, event: str, extra: dict | None = None) -> tuple[int, dict | str]:
        raw = json.dumps({"event": event, "call": {**self.call, **(extra or {})}}, separators=(",", ":"))
        return event_request(self.base, raw, sign(raw, self.key))

    def hang_up(self, extraction: dict) -> None:
        """Send what Retell sends when a call ends: started, ended, analyzed."""
        now = int(time.time() * 1000)
        ended = {"call_status": "ended", "end_timestamp": now, "duration_ms": now - self.call["start_timestamp"],
                 "disconnection_reason": "user_hangup"}
        for event, extra in [("call_started", None), ("call_ended", ended),
                             ("call_analyzed", {**ended, "call_analysis": {
                                 "custom_analysis_data": extraction, "user_sentiment": "Neutral",
                                 "call_successful": True}})]:
            status, answer = self.event(event, extra)
            if status != 200:
                raise SystemExit(f"{event}: HTTP {status}: {answer}")

    def wait_for_verdict(self, seconds: int = 45) -> dict | None:
        """Poll the public feed until the checker has looked, and any incident has settled."""
        deadline = time.time() + seconds
        seen = None
        while time.time() < deadline:
            feed = get_json(self.base, "/api/v1/calls?limit=50&origin=simulated")
            seen = next((c for c in feed["calls"] if c["call_id"] == self.call_id), None)
            if seen and seen["checked"]:
                needs_repair = [v for v in seen["verdicts"] if v["verdict"] in ("broken", "mismatch", "unreported_action")]
                repaired = [v for v in seen["verdicts"] if v["verdict"] == "repaired"]
                settled = all(i["status"] != "repaired" for i in seen["incidents"]) or repaired
                if not needs_repair or (seen["incidents"] and settled):
                    return seen
            time.sleep(1.5)
        return seen


def show(result: dict | None) -> None:
    if result is None or not result["checked"]:
        print("  The checker has not looked at this call yet. Is the ledger service running?")
        return
    print("  checker")
    if not result["verdicts"]:
        print("    nothing was promised on this call, so there is nothing to check")
    for v in result["verdicts"]:
        ref = f" {v['ref']}" if v.get("ref") else ""
        print(f"    {v['verdict'].upper():<18} {v['kind']}{ref}: {v['reason']}")
    for i in result["incidents"]:
        print(f"  repair   {i['summary']}")
        print(f"    steps: {' > '.join(s['step'] for s in i['steps'])}   outcome: {i['outcome']} ({i['status']})")


def main() -> None:
    args = [a for a in sys.argv[1:] if a]
    fault = next((a.split("=", 1)[1] for a in args if a.startswith("--fault=")), None) or None
    tenant = next((a.split("=", 1)[1] for a in args if a.startswith("--tenant=")), None) or "brasswick"
    base = next((a for a in args if not a.startswith("--")), "http://localhost:8080")
    call = Call(base, tenant=tenant, fault=fault)
    phone = f"614-555-01{random.randint(10, 99)}"
    print(f"Simulated call {call.call_id} to {base}" + (f", with fault: {fault}" if fault else "") + "\n")

    call.tool("check_service_area", {"zip": "43215"})
    day = (dt.date.today() + dt.timedelta(days=2)).isoformat()
    slots = call.tool("get_open_slots", {"job_type": "leak", "day_hint": day})
    options = slots["facts"].get("slots") or slots["facts"].get("alternatives") or []
    if not options:
        raise SystemExit("No open windows came back, so there is nothing to book.")

    book = {"slot_id": options[0]["slot_id"], "name": "Sim Caller", "phone": phone,
            "address": "118 Larch Street", "zip": "43215", "issue": "leak under the kitchen sink",
            "job_type": "leak"}
    first = call.tool("book_visit", book)
    extraction = {"booking_stated": first["ok"], "callback_promised": False, "real_job": True,
                  "call_outcome": "booked" if first["ok"] else "message_taken"}
    if first["ok"]:
        extraction["stated_ref"] = first["facts"]["ref"]
        if not fault:
            print("  (the same request again, as a retry would send it)")
            again = call.tool("book_visit", book)
            if again["facts"].get("ref") != first["facts"]["ref"]:
                raise SystemExit("The retry did not return the same booking.")
    else:
        # The agent was not told it is booked, so it does what the prompt says: take a message.
        call.tool("take_message", {"summary": "Wanted a visit for a leak. Booking could not be confirmed. Call back.",
                                   "callback_window": "today"})
        extraction["callback_promised"] = True

    call.hang_up(extraction)
    print("  Call ended. Events sent. Waiting for the checker...\n")
    show(call.wait_for_verdict())

    # Leave the demo calendar as it was.
    found = call.tool("find_booking", {"phone": phone}, quiet=True)
    for b in (found.get("facts") or {}).get("bookings") or []:
        call.tool("cancel_visit", {"ref": b["ref"], "phone": phone}, quiet=True)
    print("\n  (simulated visit cancelled again, so the demo calendar is unchanged)")


if __name__ == "__main__":
    main()
