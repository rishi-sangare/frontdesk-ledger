"""The ledger: the independent checker. It reads the front desk's data and never writes to it.

Night 1 skeleton: a health check, a heartbeat, and the first public numbers. The reconciler,
call QA and live feed are added on later nights.
"""
import asyncio
import contextlib
import logging
import os

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

HEARTBEAT_SECONDS = 30
log = logging.getLogger("ledger")

pool: AsyncConnectionPool = None


async def beat() -> None:
    async with pool.connection() as c:
        await c.execute(
            "INSERT INTO ledger.heartbeats (source, seen_at) VALUES ('ledger', now()) "
            "ON CONFLICT (source) DO UPDATE SET seen_at = now()")


async def heartbeat_loop() -> None:
    while True:
        with contextlib.suppress(Exception):
            await beat()
        await asyncio.sleep(HEARTBEAT_SECONDS)


@contextlib.asynccontextmanager
async def lifespan(_: FastAPI):
    global pool
    pool = AsyncConnectionPool(os.environ["LEDGER_DATABASE_URL"], min_size=1, max_size=5, open=False,
                               kwargs={"autocommit": True, "row_factory": dict_row})
    await pool.open()
    task = asyncio.create_task(heartbeat_loop())
    yield
    task.cancel()
    await pool.close()


app = FastAPI(title="Front Desk Ledger", docs_url=None, redoc_url=None, lifespan=lifespan)


@app.get("/healthz")
async def healthz():
    """Used by the uptime ping, Docker and n8n's heartbeat check."""
    try:
        async with pool.connection(timeout=3) as c:
            row = await (await c.execute(
                "SELECT (SELECT count(*) FROM public.schema_migrations) AS migrations, "
                "       has_table_privilege(current_user, 'ops.bookings', 'INSERT') AS can_write_ops")).fetchone()
    except Exception:
        log.exception("health check could not query the database")
        return JSONResponse({"status": "database unreachable"}, status_code=503)
    # If this role could ever write to ops, the checker is no longer independent. Say so loudly.
    if row["can_write_ops"]:
        return JSONResponse({"status": "misconfigured: checker has write access to ops"}, status_code=500)
    return {"status": "ok", "migrations": row["migrations"]}


@app.get("/api/v1/summary")
async def summary():
    """The first public numbers: counts only, no personal data."""
    async with pool.connection() as c:
        tenants = await (await c.execute(
            """
            SELECT t.id, t.name,
                   count(b.id) FILTER (WHERE b.status = 'confirmed' AND upper(b.during) > now()) AS upcoming_visits,
                   count(b.id) FILTER (WHERE b.status = 'cancelled') AS cancelled_visits
            FROM ops.tenants t LEFT JOIN ops.bookings b ON b.tenant_id = t.id
            GROUP BY t.id, t.name ORDER BY t.id
            """)).fetchall()
        mirror = await (await c.execute(
            "SELECT count(*) FILTER (WHERE status = 'pending') AS pending, "
            "       count(*) FILTER (WHERE status = 'dead') AS dead FROM ops.outbox")).fetchone()
    return {"demo": True, "tenants": tenants, "mirror_backlog": mirror}
