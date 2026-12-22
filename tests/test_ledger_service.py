"""The checker's web service, run against the test database as the read-only role."""
import os

from conftest import DB_URL, NOW, TENANT, book, connect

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


def test_schedule_shows_a_week_of_visits_and_nothing_personal(db):
    """The schedule feed: Monday to Sunday, closed days empty, a visit in its window, no caller details."""
    assert book(db, "call_sched", "2026-12-23T10:00")["ok"]
    with TestClient(app) as client:
        s = client.get("/api/v1/schedule", params={"tenant": TENANT, "start": "2026-12-24"}).json()
        assert s["week_start"] == "2026-12-21" and [d["date"] for d in s["days"]][-1] == "2026-12-27"
        days = {d["date"]: d for d in s["days"]}
        assert [x["start"] for x in days["2026-12-23"]["slots"]] == ["08:00", "10:00", "12:00", "14:00", "16:00"]
        assert days["2026-12-25"]["slots"] == [] and days["2026-12-25"]["closed_for"] == "Christmas Day"
        assert days["2026-12-27"]["slots"] == [] and days["2026-12-27"]["closed_for"] is None      # a Sunday
        (visit,) = days["2026-12-23"]["slots"][1]["visits"]
        assert visit["ref"] == "BW1042" and visit["job_type"] == "leak" and visit["calendar"] == "pending"
        assert set(visit) == {"ref", "crew", "job_type", "status", "date", "start", "origin", "channel",
                              "booked_seconds_ago", "calendar"}
        assert [c["name"] for c in s["crews"]] == ["Crew A", "Crew B"] and s["calendar"]["target"] == "stand-in"
        assert client.get("/api/v1/schedule", params={"tenant": "nobody"}).status_code == 404
        assert "activity" in client.get("/api/v1/scoreboard").json()
