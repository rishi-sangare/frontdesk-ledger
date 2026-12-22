"""Starting a browser call: limits first, the voice platform second, the key never leaves."""
import os

import httpx
import pytest

import test_ledger_service  # noqa: F401  (sets the read-only database URL and the import path)
from conftest import TENANT
from fastapi.testclient import TestClient

from app import main


@pytest.fixture()
def client(db, monkeypatch):
    db.execute("TRUNCATE ledger.web_calls RESTART IDENTITY")
    monkeypatch.setenv("RETELL_API_KEY", "key_test_only")
    monkeypatch.setenv("RETELL_AGENT_ID", "agent_test")
    sent = []

    async def fake(api_key, payload):
        sent.append((api_key, payload))
        return httpx.Response(201, json={"call_id": f"call_{len(sent)}", "access_token": "tok",
                                         "transport": "gateway", "ice_servers": [], "expires_at": 1})

    monkeypatch.setattr(main, "create_retell_web_call", fake)
    with TestClient(main.app) as c:
        c.sent = sent
        yield c


def start(client, ip="203.0.113.7"):
    return client.post("/api/v1/web-call", json={"tenant": TENANT}, headers={"cf-connecting-ip": ip})


def test_switched_off_without_a_key(client, monkeypatch):
    monkeypatch.setenv("RETELL_API_KEY", "")
    r = start(client)
    assert r.status_code == 503 and r.json()["error"] == "calls_off"
    assert client.sent == []


def test_starts_a_call_with_the_tenant_facts(client, db):
    r = start(client)
    assert r.status_code == 200
    body = r.json()
    assert body["call_id"] == "call_1" and body["access_token"] == "tok" and body["max_seconds"] == 480
    assert "key_test_only" not in r.text
    key, payload = client.sent[0]
    assert key == "key_test_only" and payload["agent_id"] == "agent_test"
    assert payload["metadata"]["tenant"] == TENANT and payload["metadata"]["origin"] == "organic"
    v = payload["retell_llm_dynamic_variables"]
    assert v["company_name"] == "Brasswick Plumbing & Heating" and v["tenant_id"] == TENANT
    assert all(isinstance(x, str) for x in v.values())
    row = db.execute("SELECT * FROM ledger.web_calls").fetchone()
    assert row["call_id"] == "call_1" and row["outcome"] == "started"
    assert "203.0.113.7" not in str(row)


def test_calls_per_visitor_per_day(client, db):
    limit = db.execute("SELECT (config#>>'{limits,calls_per_caller_per_day}')::int AS n FROM ops.tenants WHERE id = %s",
                       (TENANT,)).fetchone()["n"]
    assert [start(client).status_code for _ in range(limit + 1)] == [200] * limit + [429]
    assert start(client).json()["error"] == "visitor_limit"
    assert start(client, ip="203.0.113.99").status_code == 200      # someone else is not affected
    assert len(client.sent) == limit + 1


def test_daily_total(client, db):
    db.execute("INSERT INTO ledger.web_calls (tenant_id, visitor, outcome) "
               "SELECT %s, 'v' || g, 'started' FROM generate_series(1, 60) g", (TENANT,))
    r = start(client)
    assert r.status_code == 429 and r.json()["error"] == "daily_limit"
    assert client.sent == []


def test_a_failed_start_does_not_use_up_the_limit(client, db, monkeypatch):
    async def down(api_key, payload):
        return httpx.Response(500, json={"message": "boom"})
    monkeypatch.setattr(main, "create_retell_web_call", down)
    assert [start(client).status_code for _ in range(5)] == [502] * 5
    assert db.execute("SELECT count(*) AS n FROM ledger.web_calls WHERE outcome = 'started'").fetchone()["n"] == 0


def test_out_of_credit_is_said_plainly(client, monkeypatch):
    async def broke(api_key, payload):
        return httpx.Response(402, json={"message": "payment required"})
    monkeypatch.setattr(main, "create_retell_web_call", broke)
    r = start(client)
    assert r.status_code == 503 and r.json()["error"] == "out_of_credit"


def test_unknown_company(client):
    r = client.post("/api/v1/web-call", json={"tenant": "nope"})
    assert r.status_code == 404


# ---------------------------------------------------------------- faults, leads, the second company, the stand-in mirror

def test_fault_goes_into_the_signed_metadata_and_only_known_faults(client):
    r = client.post("/api/v1/web-call", json={"tenant": TENANT, "fault": "lost_booking"}, headers={"cf-connecting-ip": "203.0.113.20"})
    assert r.status_code == 200
    assert client.sent[-1][1]["metadata"]["fault"] == "lost_booking" and client.sent[-1][1]["metadata"]["origin"] == "injected"
    r = client.post("/api/v1/web-call", json={"tenant": TENANT, "fault": "drop_tables"}, headers={"cf-connecting-ip": "203.0.113.20"})
    assert r.status_code == 400 and r.json()["error"] == "unknown_fault"


def test_lead_call_back_opens_with_the_reason_and_works_once(client, db):
    db.execute("TRUNCATE ops.leads RESTART IDENTITY")
    token = db.execute("SELECT ops.lead_create(%s, 'water heaters', true, 'You may call me back.') AS r", (TENANT,)).fetchone()["r"]["lead"]
    r = client.post("/api/v1/web-call", json={"tenant": TENANT, "lead": token}, headers={"cf-connecting-ip": "203.0.113.21"})
    assert r.status_code == 200
    payload = client.sent[-1][1]
    assert payload["metadata"]["lead"] == token
    assert payload["retell_llm_dynamic_variables"]["greeting"] == "Hi, this is Brasswick Plumbing & Heating calling you back about water heaters."
    assert "calling the customer back" in payload["retell_llm_dynamic_variables"]["lead_note"]
    again = client.post("/api/v1/web-call", json={"tenant": TENANT, "lead": token}, headers={"cf-connecting-ip": "203.0.113.21"})
    assert again.status_code == 400 and again.json()["error"] == "unknown_lead"
    made_up = client.post("/api/v1/web-call", json={"tenant": TENANT, "lead": "0" * 32}, headers={"cf-connecting-ip": "203.0.113.21"})
    assert made_up.status_code == 400


def test_an_ordinary_call_says_it_is_inbound(client):
    start(client, ip="203.0.113.22")
    v = client.sent[-1][1]["retell_llm_dynamic_variables"]
    assert v["greeting"] == "Thanks for calling Brasswick Plumbing & Heating, this is Maya." and "inbound" in v["lead_note"]


@pytest.fixture()
def wrenlow(db):
    from conftest import ROOT, load_tenant
    load_tenant(db, str(ROOT / "tenants" / "wrenlow.yaml"))
    yield
    db.execute("DELETE FROM ops.tasks WHERE tenant_id = 'wrenlow'")
    db.execute("DELETE FROM ops.tool_calls WHERE tenant_id = 'wrenlow'")
    db.execute("DELETE FROM ops.calls WHERE tenant_id = 'wrenlow'")
    db.execute("DELETE FROM ops.outbox WHERE tenant_id = 'wrenlow'")
    db.execute("DELETE FROM ops.bookings WHERE tenant_id = 'wrenlow'")
    db.execute("DELETE FROM ops.customers WHERE tenant_id = 'wrenlow'")
    db.execute("DELETE FROM ops.tenants WHERE id = 'wrenlow'")


def test_second_company_needs_its_own_agent_and_gets_its_own_facts(client, wrenlow, monkeypatch):
    r = client.post("/api/v1/web-call", json={"tenant": "wrenlow"}, headers={"cf-connecting-ip": "203.0.113.23"})
    assert r.status_code == 503 and "Wrenlow Legal" in r.json()["message"]       # never answered by the plumber's agent
    monkeypatch.setenv("RETELL_AGENTS", "brasswick=agent_test,wrenlow=agent_law")
    r = client.post("/api/v1/web-call", json={"tenant": "wrenlow"}, headers={"cf-connecting-ip": "203.0.113.23"})
    assert r.status_code == 200
    payload = client.sent[-1][1]
    assert payload["agent_id"] == "agent_law" and payload["metadata"]["tenant"] == "wrenlow"
    assert payload["retell_llm_dynamic_variables"]["company_name"] == "Wrenlow Legal"
    names = [c["id"] for c in client.get("/api/v1/companies").json()]
    assert names == ["brasswick", "wrenlow"]


def test_second_company_books_through_the_same_functions(db, wrenlow):
    from test_dispatch import call, dispatch
    c = call("call_law_1", tenant="wrenlow")
    assert dispatch(db, "check_service_area", {"zip": "43215"}, c)["code"] == "IN_AREA"
    slots = dispatch(db, "get_open_slots", {"job_type": "landlord_tenant"}, c)["facts"]
    slot = (slots.get("slots") or slots.get("alternatives"))[0]["slot_id"]
    r = dispatch(db, "book_visit", {"slot_id": slot, "name": "Dana Whitfield", "phone": "614-555-0142",
                                    "address": "office consultation", "zip": "43215", "issue": "landlord", "job_type": "landlord_tenant"}, c)
    assert r["code"] == "BOOKED" and r["facts"]["ref"].startswith("WL") and r["facts"]["crew"] == "attorney-a"
    row = db.execute("SELECT upper(during) - lower(during) AS length FROM ops.bookings WHERE ref = %s", (r["facts"]["ref"],)).fetchone()
    assert row["length"].total_seconds() == 3600                                  # an hour, not a two-hour window


def test_standin_mirror_needs_the_secret_and_reads_back(client, db, monkeypatch):
    db.execute("TRUNCATE ledger.standin_mirror")
    monkeypatch.setenv("MIRROR_SECRET", "s3cret-for-tests")
    row = {"action": "upsert", "kind": "calendar", "tenant": TENANT, "ref": "BW1042", "status": "confirmed",
           "start": "2026-12-22T19:00:00+00:00", "end": "2026-12-22T21:00:00+00:00", "title": "Leak visit BW1042"}
    assert client.post("/standin-mirror", json=row).status_code == 401
    assert client.post("/standin-mirror?secret=wrong", json=row).status_code == 401
    ok = client.post("/standin-mirror?secret=s3cret-for-tests", json=row).json()
    assert ok == {"ok": True, "external_id": "standin-calendar-BW1042",
                  "readback": {"ref": "BW1042", "status": "confirmed", "start": "2026-12-22T19:00:00+00:00"}}
    listed = client.post("/standin-mirror?secret=s3cret-for-tests", json={"action": "list", "tenant": TENANT}).json()
    assert [(e["ref"], e["start"]) for e in listed["calendar"]] == [("BW1042", "2026-12-22T19:00:00+00:00")]
    gone = client.post("/standin-mirror?secret=s3cret-for-tests", json={**row, "action": "delete"}).json()
    assert gone["readback"] == {"ref": "BW1042", "status": "cancelled"}
    assert client.post("/standin-mirror?secret=s3cret-for-tests", json={"action": "list", "tenant": TENANT}).json()["calendar"] == []


# ---------------------------------------------------------------- what the page shows about a call and a company

def test_feed_shows_the_cost_lines_the_voice_platform_reported(client, db):
    from test_dispatch import call, dispatch
    dispatch(db, "check_service_area", {"zip": "43215"}, call("call_cost_1"))
    cost = {"combined_cost": 16.974, "total_duration_seconds": 123, "product_costs": [
        {"product": "retell_voice_engine", "unit_price": 0.0916667, "cost": 11.2750041},
        {"product": "platform_tts", "unit_price": 0.025, "cost": 3.075},
        {"product": "gpt_4_1_mini", "unit_price": 0.0213333, "cost": 2.6239959}]}
    db.execute("SELECT ops.call_event(%s)", (main.json.dumps({"event": "call_ended", "call": {
        "call_id": "call_cost_1", "metadata": {"tenant": TENANT}, "duration_ms": 122901, "call_cost": cost}}),))
    row = next(c for c in client.get("/api/v1/calls").json()["calls"] if c["call_id"] == "call_cost_1")
    assert row["company"] == "Brasswick Plumbing & Heating" and row["cost_cents"] == 16.974
    assert row["cost_parts"] == [
        {"product": "retell_voice_engine", "cents": 11.28, "cents_per_minute": 5.5},
        {"product": "platform_tts", "cents": 3.08, "cents_per_minute": 1.5},
        {"product": "gpt_4_1_mini", "cents": 2.62, "cents_per_minute": 1.28}]
    assert "from_number" not in str(row)


def test_a_call_with_no_cost_yet_has_no_cost_lines(client, db):
    from test_dispatch import call, dispatch
    dispatch(db, "check_service_area", {"zip": "43215"}, call("call_cost_2"))
    row = next(c for c in client.get("/api/v1/calls").json()["calls"] if c["call_id"] == "call_cost_2")
    assert row["cost_cents"] is None and row["cost_parts"] == []


def test_companies_say_their_limits_and_phone_number_if_they_have_one(client, monkeypatch):
    c = client.get("/api/v1/companies").json()[0]
    assert c["phone"] is None and c["max_call_seconds"] >= 60 and c["calls_per_caller_per_day"] >= 1
    monkeypatch.setenv("PHONE_NUMBERS", "brasswick=+16145550100")
    assert client.get("/api/v1/companies").json()[0]["phone"] == "+16145550100"


# ---------------------------------------------------------------- calls that arrive by phone

def inbound(client, caller="+16145550142", to="+16145550100", key="key_test_only", age_ms=0, call_id="call_phone_1"):
    import hashlib, hmac, json, time
    raw = json.dumps({"event": "call_inbound", "call_inbound": {"call_id": call_id, "from_number": caller, "to_number": to}})
    ts = str(int(time.time() * 1000) - age_ms)
    sig = hmac.new(key.encode(), (raw + ts).encode(), hashlib.sha256).hexdigest()
    return client.post("/api/v1/inbound-call", content=raw,
                       headers={"X-Retell-Signature": f"v={ts},d={sig}", "Content-Type": "application/json"})


def test_a_phone_call_gets_the_company_facts_and_is_counted(client, db):
    r = inbound(client)
    assert r.status_code == 200
    answer = r.json()["call_inbound"]
    assert answer["override_agent_id"] == "agent_test"
    assert answer["metadata"]["tenant"] == TENANT and answer["metadata"]["origin"] == "organic"
    v = answer["dynamic_variables"]
    assert v["company_name"] == "Brasswick Plumbing & Heating" and v["tenant_id"] == TENANT
    assert all(isinstance(x, str) for x in v.values())
    row = db.execute("SELECT * FROM ledger.web_calls").fetchone()
    assert row["call_id"] == "call_phone_1" and row["outcome"] == "started"
    assert "6145550142" not in str(row) and "6145550142" not in r.text         # the caller's number is not kept


def test_an_unsigned_or_stale_phone_webhook_is_refused(client, db):
    assert inbound(client, key="another-key").status_code == 401
    assert inbound(client, age_ms=10 * 60 * 1000).status_code == 401
    assert client.post("/api/v1/inbound-call", json={"call_inbound": {}}).status_code == 401
    assert db.execute("SELECT count(*) AS n FROM ledger.web_calls").fetchone()["n"] == 0


def test_phone_calls_share_the_limits(client, db):
    per_caller = db.execute("SELECT (config#>>'{limits,calls_per_caller_per_day}')::int AS n FROM ops.tenants WHERE id = %s",
                            (TENANT,)).fetchone()["n"]
    answers = [inbound(client, call_id=f"call_p{i}").json()["call_inbound"] for i in range(per_caller + 1)]
    assert all("override_agent_id" in a for a in answers[:per_caller]) and answers[-1] == {"reject": True}
    assert "override_agent_id" in inbound(client, caller="+16145550143").json()["call_inbound"]      # someone else still gets through


def test_callers_who_withhold_their_number_share_one_allowance(client, db):
    per_caller = db.execute("SELECT (config#>>'{limits,calls_per_caller_per_day}')::int AS n FROM ops.tenants WHERE id = %s",
                            (TENANT,)).fetchone()["n"]
    hidden = ["", "anonymous", "Restricted", "+1"]              # what carriers send when there is no number
    answers = [inbound(client, caller=hidden[i % len(hidden)], call_id=f"call_h{i}").json()["call_inbound"]
               for i in range(per_caller + 1)]
    assert all("override_agent_id" in a for a in answers[:per_caller]) and answers[-1] == {"reject": True}
    assert "override_agent_id" in inbound(client, call_id="call_shown").json()["call_inbound"]   # a caller who shows a number is unaffected


def spend_today(db, dollars):
    """A finished call that the voice platform charged this much for."""
    from test_dispatch import call, dispatch
    dispatch(db, "check_service_area", {"zip": "43215"}, call("call_spent"))
    db.execute("UPDATE ops.calls SET cost_cents = %s, started_at = now() WHERE call_id = 'call_spent'", (dollars * 100,))


def test_the_daily_budget_closes_the_line_for_browser_and_phone(client, db):
    budget = db.execute("SELECT (config#>>'{limits,daily_budget_usd}')::numeric AS n FROM ops.tenants WHERE id = %s",
                        (TENANT,)).fetchone()["n"]
    spend_today(db, float(budget) - 0.01)
    assert start(client).status_code == 200 and "override_agent_id" in inbound(client).json()["call_inbound"]
    assert client.get("/api/v1/companies").json()[0]["resting"] is None
    spend_today(db, float(budget))
    r = start(client, ip="203.0.113.8")
    assert r.status_code == 429 and r.json()["error"] == "daily_budget"
    assert inbound(client, caller="+16145550150", call_id="call_late").json()["call_inbound"] == {"reject": True}
    assert "budget" in client.get("/api/v1/companies").json()[0]["resting"]
    assert len(client.sent) == 1                                 # nothing reached the voice platform after the cap


def test_yesterdays_spending_does_not_count(client, db):
    spend_today(db, 1000)
    db.execute("UPDATE ops.calls SET started_at = now() - interval '2 days', created_at = now() - interval '2 days' "
               "WHERE call_id = 'call_spent'")
    assert start(client).status_code == 200


def test_the_dialled_number_picks_the_company(client, wrenlow, monkeypatch):
    monkeypatch.setenv("RETELL_AGENTS", "brasswick=agent_test,wrenlow=agent_law")
    monkeypatch.setenv("PHONE_NUMBERS", "brasswick=+16145550100,wrenlow=+16145550101")
    law = inbound(client, to="+16145550101").json()["call_inbound"]
    assert law["override_agent_id"] == "agent_law" and law["metadata"]["tenant"] == "wrenlow"
    assert inbound(client, to="+16145550100", caller="+16145550150").json()["call_inbound"]["metadata"]["tenant"] == TENANT


# ---------------------------------------------------------------- the free phone number (LiveKit room, bridged to the agent)

@pytest.fixture()
def bridge(client, monkeypatch):
    monkeypatch.setenv("LIVEKIT_URL", "wss://demo.livekit.test")
    monkeypatch.setenv("LIVEKIT_API_KEY", "lk_key")
    monkeypatch.setenv("LIVEKIT_API_SECRET", "lk_secret")
    monkeypatch.setenv("PHONE_NUMBERS", "brasswick=+14155550100")
    main.bridged.clear()
    client.registered, client.livekit = [], []

    async def register(api_key, payload):
        client.registered.append(payload)
        return httpx.Response(201, json={"call_id": f"call_reg_{len(client.registered)}", "call_status": "registered"})

    async def livekit(path, body, room):
        client.livekit.append((path, body, room))
        return httpx.Response(200, json={})

    monkeypatch.setattr(main, "register_retell_phone_call", register)
    monkeypatch.setattr(main, "livekit_call", livekit)
    return client


def livekit_event(client, event="participant_joined", identity="sip_+15105550142", sid="PA_1", secret="lk_secret", kind="SIP"):
    import base64, hashlib, json, time
    raw = json.dumps({"event": event, "room": {"name": "call_+15105550142_AbCd"}, "participant": {
        "sid": sid, "identity": identity, "kind": kind, "attributes": {
            "sip.phoneNumber": "+15105550142", "sip.trunkPhoneNumber": "+14155550100", "sip.callStatus": "ringing"}}})
    token = main.jwt_sign({"iss": "lk_key", "exp": int(time.time()) + 300,
                           "sha256": base64.b64encode(hashlib.sha256(raw.encode()).digest()).decode()}, secret)
    return client.post("/api/v1/livekit", content=raw, headers={"Authorization": token, "Content-Type": "application/webhook+json"})


def test_a_call_to_the_free_number_is_registered_and_joined_to_the_agent(bridge, db):
    r = livekit_event(bridge)
    assert r.status_code == 200 and r.json() == {"ok": True, "did": "bridged", "call_id": "call_reg_1"}
    sent = bridge.registered[0]
    assert sent["agent_id"] == "agent_test" and sent["metadata"]["tenant"] == TENANT and sent["direction"] == "inbound"
    assert sent["retell_llm_dynamic_variables"]["company_name"] == "Brasswick Plumbing & Heating"
    path, body, room = bridge.livekit[0]
    assert path == "livekit.SIP/CreateSIPParticipant" and room == "call_+15105550142_AbCd"
    assert body["trunk"] == {"hostname": "sip.retellai.com", "transport": "SIP_TRANSPORT_TCP"}
    assert body["sip_call_to"] == "call_reg_1" and body["room_name"] == room
    # The caller's number is not passed on to the voice platform: not in what is registered,
    # and the SIP leg is dialled from the company's own number.
    assert "5105550142" not in str(sent) and body["sip_number"] == "+14155550100"
    row = db.execute("SELECT * FROM ledger.web_calls").fetchone()
    assert row["call_id"] == "call_reg_1" and row["outcome"] == "started" and "5105550142" not in str(row)


def test_the_bridge_dials_once_and_ignores_its_own_leg(bridge):
    assert livekit_event(bridge).json()["did"] == "bridged"
    assert livekit_event(bridge).json()["did"] == "already"            # the same webhook delivered again
    assert livekit_event(bridge, identity="front-desk", sid="PA_2").json()["did"] == "nothing"
    assert livekit_event(bridge, kind="STANDARD", sid="PA_3").json()["did"] == "nothing"
    assert len(bridge.registered) == 1 and len(bridge.livekit) == 1


def test_when_one_side_hangs_up_the_room_is_closed(bridge):
    livekit_event(bridge)
    assert livekit_event(bridge, event="participant_left").json()["did"] == "closed"
    assert bridge.livekit[-1][0] == "livekit.RoomService/DeleteRoom" and bridge.livekit[-1][1] == {"room": "call_+15105550142_AbCd"}


def test_the_bridge_refuses_unsigned_events_and_is_off_without_its_keys(bridge, monkeypatch):
    assert livekit_event(bridge, secret="someone-elses").status_code == 401
    assert bridge.post("/api/v1/livekit", json={"event": "participant_joined"}).status_code == 401
    assert bridge.registered == []
    monkeypatch.setenv("LIVEKIT_API_SECRET", "")
    assert livekit_event(bridge).status_code == 503


def test_a_call_the_platform_will_not_take_is_hung_up_and_not_counted(bridge, db, monkeypatch):
    async def broke(api_key, payload):
        return httpx.Response(402, json={"message": "payment required"})
    monkeypatch.setattr(main, "register_retell_phone_call", broke)
    assert livekit_event(bridge).json()["did"] == "failed"
    assert bridge.livekit[-1][0] == "livekit.RoomService/DeleteRoom"
    assert db.execute("SELECT outcome FROM ledger.web_calls").fetchone()["outcome"] == "failed_402"
