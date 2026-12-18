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
