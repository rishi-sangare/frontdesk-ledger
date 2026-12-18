"""Play a scripted call against the tool webhook, signed the way Retell signs.

No voice, no Retell account, no cost: this sends the same HTTP requests the voice agent
would send during a call and prints what the agent would be told to say.

    make sim                      (against http://localhost:8080)
    make sim BASE=https://...     (against a public address)

The call is marked `simulated`, so it never counts as a real call in any number.
"""
import datetime as dt
import hashlib
import hmac
import json
import os
import pathlib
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


def tool_request(base: str, raw: str, signature: str | None) -> tuple[int, dict | str]:
    headers = {"Content-Type": "application/json"}
    if signature is not None:
        headers["X-Retell-Signature"] = signature
    req = urllib.request.Request(base.rstrip("/") + "/webhook/retell/tool", data=raw.encode(),
                                 headers=headers, method="POST")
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


class Call:
    def __init__(self, base: str, tenant: str = "brasswick", key: str | None = None):
        self.base, self.key = base, key or signing_key()
        self.call = {
            "call_id": "call_sim_" + uuid.uuid4().hex[:20], "call_type": "web_call",
            "call_status": "ongoing", "start_timestamp": int(time.time() * 1000),
            "metadata": {"tenant": tenant, "origin": "simulated"},
            "retell_llm_dynamic_variables": {"tenant_id": tenant, "build_hash": "simulator"},
            "transcript": "Agent: Thanks for calling.\nUser: Hi.\n",
        }

    def body(self, name: str, args: dict) -> str:
        return json.dumps({"name": name, "args": args, "call": self.call}, separators=(",", ":"))

    def tool(self, name: str, args: dict) -> dict:
        raw = self.body(name, args)
        started = time.perf_counter()
        status, answer = tool_request(self.base, raw, sign(raw, self.key))
        ms = (time.perf_counter() - started) * 1000
        if status != 200 or not isinstance(answer, dict):
            raise SystemExit(f"{name}: HTTP {status}: {answer}")
        print(f"  tool  {name}({', '.join(f'{k}={v!r}' for k, v in args.items())})")
        print(f"  agent \"{answer['say']}\"   [{answer['code']}, {ms:.0f} ms]\n")
        return answer


def main() -> None:
    base = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8080"
    call = Call(base)
    print(f"Simulated call {call.call['call_id']} to {base}\n")

    call.tool("check_service_area", {"zip": "43215"})
    day = (dt.date.today() + dt.timedelta(days=2)).isoformat()
    slots = call.tool("get_open_slots", {"job_type": "leak", "day_hint": day})
    options = slots["facts"].get("slots") or slots["facts"].get("alternatives") or []
    if not options:
        raise SystemExit("No open windows came back, so there is nothing to book.")
    slot_id = options[0]["slot_id"]

    args = {"slot_id": slot_id, "name": "Sim Caller", "phone": "614-555-0142",
            "address": "118 Larch Street", "zip": "43215", "issue": "leak under the kitchen sink",
            "job_type": "leak"}
    first = call.tool("book_visit", args)
    print("  (the same request again, as a retry would send it)")
    again = call.tool("book_visit", args)
    if first["code"] != "BOOKED" or again["facts"].get("ref") != first["facts"].get("ref"):
        raise SystemExit("The retry did not return the same booking.")

    call.tool("find_booking", {"phone": "614-555-0142"})
    call.tool("cancel_visit", {"ref": first["facts"]["ref"], "phone": "614-555-0142"})
    print("Done: booked once, the retry booked nothing new, and the visit was cancelled again.")


if __name__ == "__main__":
    main()
