"""The ledger: the independent checker. It reads the front desk's data and never writes to it.

So far: a health check, a heartbeat, the first public numbers, and the gate that starts
browser calls. The reconciler, call QA and live feed are added on later nights.
"""
import asyncio
import contextlib
import datetime as dt
import hashlib
import logging
import os

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

HEARTBEAT_SECONDS = 30
RETELL_WEB_CALL_URL = "https://api.retellai.com/v3/create-web-call"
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


# ---------------------------------------------------------------------------------------
# Browser calls. The page never talks to the voice platform with a key of its own: it asks
# here, the limits are checked, and only then is a call created. The key stays on the server.
# ---------------------------------------------------------------------------------------

class WebCallRequest(BaseModel):
    tenant: str = "brasswick"


def refuse(status: int, error: str, message: str) -> JSONResponse:
    return JSONResponse({"error": error, "message": message}, status_code=status)


def visitor_id(request: Request) -> str:
    """A hash that is the same for one connection for one day. The address itself is not kept."""
    ip = (request.headers.get("cf-connecting-ip")
          or request.headers.get("x-forwarded-for", "").split(",")[0].strip()
          or (request.client.host if request.client else "unknown"))
    day = dt.datetime.now(dt.timezone.utc).date().isoformat()
    salt = os.environ.get("VISITOR_SALT") or os.environ["LEDGER_DATABASE_URL"]
    return hashlib.sha256(f"{day}|{ip}|{salt}".encode()).hexdigest()[:24]


async def create_retell_web_call(api_key: str, payload: dict) -> httpx.Response:
    async with httpx.AsyncClient(timeout=10) as http:
        return await http.post(RETELL_WEB_CALL_URL, json=payload,
                               headers={"Authorization": f"Bearer {api_key}"})


@app.post("/api/v1/web-call")
async def web_call(body: WebCallRequest, request: Request):
    api_key = os.environ.get("RETELL_API_KEY", "").strip()
    agent_id = os.environ.get("RETELL_AGENT_ID", "").strip()
    if not api_key or not agent_id:
        return refuse(503, "calls_off", "Browser calls are not switched on yet.")

    visitor = visitor_id(request)
    async with pool.connection() as c:
        tenant = await (await c.execute(
            "SELECT id, config FROM ops.tenants WHERE id = %s", (body.tenant,))).fetchone()
        if tenant is None:
            return refuse(404, "unknown_company", "That demo company does not exist.")
        limits = tenant["config"].get("limits", {})
        used = await (await c.execute(
            "SELECT count(*) FILTER (WHERE visitor = %s) AS mine, count(*) AS everyone "
            "FROM ledger.web_calls WHERE outcome = 'started' AND created_at >= date_trunc('day', now())",
            (visitor,))).fetchone()
        if used["mine"] >= limits.get("calls_per_caller_per_day", 3):
            return refuse(429, "visitor_limit",
                          "You have used today's test calls from this connection. Try again tomorrow.")
        if used["everyone"] >= limits.get("calls_per_day", 60):
            return refuse(429, "daily_limit",
                          "The demo line has reached today's call limit. It opens again tomorrow.")
        # Count the call before it is created, so two clicks at once cannot both slip under a limit.
        row = await (await c.execute(
            "INSERT INTO ledger.web_calls (tenant_id, visitor, outcome) VALUES (%s, %s, 'started') RETURNING id",
            (tenant["id"], visitor))).fetchone()

    variables = dict(tenant["config"].get("agent_vars", {}))
    variables["build_hash"] = os.environ.get("BUILD_HASH", "dev")
    payload = {
        "agent_id": agent_id,
        "metadata": {"tenant": tenant["id"], "visitor": visitor[:12], "origin": "organic"},
        "retell_llm_dynamic_variables": variables,
    }
    try:
        r = await create_retell_web_call(api_key, payload)
        created = r.json() if r.status_code < 300 else None
    except Exception:
        log.exception("could not reach the voice platform")
        r, created = None, None

    async with pool.connection() as c:
        if created is None:
            status = r.status_code if r is not None else 0
            await c.execute("UPDATE ledger.web_calls SET outcome = %s WHERE id = %s",
                            (f"failed_{status}", row["id"]))
            if status == 402:
                return refuse(503, "out_of_credit", "The demo line is out of credit for now.")
            return refuse(502, "voice_platform", "The call could not be started. Try again in a minute.")
        await c.execute("UPDATE ledger.web_calls SET call_id = %s WHERE id = %s",
                        (created.get("call_id"), row["id"]))

    return {
        "call_id": created.get("call_id"),
        "access_token": created.get("access_token"),
        "transport": created.get("transport"),
        "ice_servers": created.get("ice_servers"),
        "max_seconds": limits.get("max_call_seconds", 240),
    }
