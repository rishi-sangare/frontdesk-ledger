import datetime as dt
import os
import pathlib
import sys

import psycopg
import pytest
from psycopg.rows import dict_row

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from load_tenant import load_tenant  # noqa: E402
from migrate import migrate  # noqa: E402

DB_URL = os.environ.get("TEST_DATABASE_URL", "postgresql://postgres:test@127.0.0.1:55432/fdl_test")
TENANT = "brasswick"

# Monday 21 Dec 2026, 9:00 am in Columbus (UTC-5). With a two-hour lead time the first
# window the agent may offer starts at noon that day.
NOW = dt.datetime(2026, 12, 21, 14, 0, tzinfo=dt.timezone.utc)

DATA_TABLES = [
    "ops.receipts", "ops.outbox", "ops.bookings", "ops.booking_attempts", "ops.busy_blocks",
    "ops.customers", "ops.tasks", "ops.tool_calls", "ops.calls", "ops.call_events",
    "ops.incident_events", "ops.incidents", "ops.messages", "ops.sequences", "ops.leads", "ops.sync_log", "ops.settings",
    "ledger.verdicts", "ledger.evidence", "ledger.claims", "ledger.reconcile_runs",
]


def connect():
    return psycopg.connect(DB_URL, autocommit=True, row_factory=dict_row)


@pytest.fixture(scope="session", autouse=True)
def database():
    with connect() as c:
        c.execute("DROP SCHEMA IF EXISTS ops CASCADE; DROP SCHEMA IF EXISTS ledger CASCADE; "
                  "DROP TABLE IF EXISTS public.schema_migrations")
        migrate(c)
        load_tenant(c, str(ROOT / "tenants" / "brasswick.yaml"))
    yield


@pytest.fixture()
def db(database):
    with connect() as c:
        c.execute("TRUNCATE " + ", ".join(DATA_TABLES) + " RESTART IDENTITY CASCADE")
        c.execute("ALTER SEQUENCE ops.booking_ref_seq RESTART WITH 1042")
        yield c


def book(conn, call_id, slot_id, phone="614-555-0142", name="Dana Whitfield", zip_code="43215",
         address="118 Larch Street", issue="leak under the kitchen sink", now=NOW):
    return conn.execute(
        "SELECT ops.book_visit(%s, %s, %s, %s, %s, %s, %s, %s, 'leak', 'test-build', %s) AS r",
        (TENANT, call_id, slot_id, name, phone, address, zip_code, issue, now),
    ).fetchone()["r"]


def confirmed(conn):
    return conn.execute(
        "SELECT * FROM ops.bookings WHERE status = 'confirmed' ORDER BY id").fetchall()
