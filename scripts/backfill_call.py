"""Fetch a finished call from Retell and replay its end-of-call events into the front desk.

Use it when the events did not arrive, for example the tunnel was down when the call ended:

    make backfill CALL=call_abc123

The events are signed like Retell signs them and go through the same webhook, so they are
verified, stored once, and checked like any other. Running it twice changes nothing.
"""
import json
import sys
import urllib.error
import urllib.request

from sim_call import env_value, event_request, sign


def main() -> None:
    if len(sys.argv) < 2 or not sys.argv[1]:
        raise SystemExit("Which call? make backfill CALL=call_...")
    call_id = sys.argv[1]
    base = sys.argv[2] if len(sys.argv) > 2 and sys.argv[2] else "http://localhost:8080"
    key = env_value("RETELL_API_KEY")
    if not key:
        raise SystemExit("RETELL_API_KEY is not set in .env.")
    req = urllib.request.Request(f"https://api.retellai.com/v2/get-call/{call_id}",
                                 headers={"Authorization": f"Bearer {key}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            call = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        raise SystemExit(f"Retell answered {e.code} for {call_id}.")
    if call.get("call_status") != "ended":
        raise SystemExit(f"That call is not finished yet (status: {call.get('call_status')}).")

    events = ["call_ended"] + (["call_analyzed"] if call.get("call_analysis") else [])
    for event in events:
        raw = json.dumps({"event": event, "call": call}, separators=(",", ":"))
        status, answer = event_request(base, raw, sign(raw, key))
        print(f"  {event}: HTTP {status} {answer}")


if __name__ == "__main__":
    main()
