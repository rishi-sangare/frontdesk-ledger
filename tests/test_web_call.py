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
    assert body["call_id"] == "call_1" and body["access_token"] == "tok" and body["max_seconds"] == 240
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


def test_three_calls_per_visitor_per_day(client):
    assert [start(client).status_code for _ in range(4)] == [200, 200, 200, 429]
    assert start(client).json()["error"] == "visitor_limit"
    assert start(client, ip="203.0.113.99").status_code == 200      # someone else is not affected
    assert len(client.sent) == 4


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
    assert v["greeting"] == "Thanks for calling Brasswick Plumbing & Heating." and "inbound" in v["lead_note"]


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
