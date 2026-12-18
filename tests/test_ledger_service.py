"""The checker's web service, run against the test database as the read-only role."""
import os

from conftest import DB_URL, TENANT, connect

os.environ["LEDGER_SWEEP"] = "off"     # tests run the checker by hand
os.environ["LEDGER_DATABASE_URL"] = DB_URL + "?options=-c%20role%3Dledger_ro"

import pathlib  # noqa: E402
import sys  # noqa: E402

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "ledger"))

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402


def test_health_and_first_numbers(db):
    with TestClient(app) as client:
        h = client.get("/healthz")
        n = len(list((pathlib.Path(__file__).resolve().parent.parent / "db" / "migrations").glob("*.sql")))
        assert h.status_code == 200 and h.json() == {"status": "ok", "migrations": n}

        s = client.get("/api/v1/summary").json()
        assert s["demo"] is True
        assert s["tenants"] == [{"id": TENANT, "name": "Brasswick Plumbing & Heating",
                                 "upcoming_visits": 0, "cancelled_visits": 0}]
        assert s["mirror_backlog"] == {"pending": 0, "dead": 0}

    with connect() as c:
        beat = c.execute("SELECT source FROM ledger.heartbeats").fetchall()
        assert beat == [{"source": "ledger"}]


def test_health_fails_loudly_if_the_checker_can_write(db):
    """If someone grants the checker write access to the front desk's tables, /healthz goes red."""
    with connect() as c:
        c.execute("GRANT INSERT ON ops.bookings TO ledger_ro")
        try:
            with TestClient(app) as client:
                h = client.get("/healthz")
                assert h.status_code == 500 and "write access" in h.json()["status"]
        finally:
            c.execute("REVOKE INSERT ON ops.bookings FROM ledger_ro")
