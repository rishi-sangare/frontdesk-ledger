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

from . import reconcile

HEARTBEAT_SECONDS = 30
SWEEP_SECONDS = 5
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


async def sweep_loop() -> None:
    """Every few seconds: check calls that have finished, and look again at anything repaired."""
    while True:
        try:
            async with pool.connection() as c:
                await reconcile.sweep(c)
        except Exception:
            log.exception("sweep failed")
        await asyncio.sleep(SWEEP_SECONDS)


@contextlib.asynccontextmanager
async def lifespan(_: FastAPI):
    global pool
    pool = AsyncConnectionPool(os.environ["LEDGER_DATABASE_URL"], min_size=1, max_size=5, open=False,
                               kwargs={"autocommit": True, "row_factory": dict_row})
    await pool.open()
    tasks = [asyncio.create_task(heartbeat_loop())]
    if os.environ.get("LEDGER_SWEEP", "on") != "off":
        tasks.append(asyncio.create_task(sweep_loop()))
    yield
    for t in tasks:
        t.cancel()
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

FAULTS = {
    "lost_booking": {
        "title": "Lose my booking",
        "what": "The agent confirms your visit. A moment later the booking is gone.",
        "expect": "The checker marks the promise broken and the repair workflow books it again.",
    },
    "wrong_time": {
        "title": "Store the wrong time",
        "what": "The agent says one time. The booking is stored in a later one.",
        "expect": "The checker finds the difference and the repair workflow moves it back.",
    },
    "lost_reply": {
        "title": "Lose the answer",
        "what": "The booking is stored, but the answer never reaches the agent.",
        "expect": "The agent says it could not confirm. The checker finds the booking nobody mentioned and a person is asked to call you.",
    },
    "tool_down": {
        "title": "Break the booking tool",
        "what": "The booking tool fails when the agent tries to book.",
        "expect": "The agent does not say you are booked. It takes a message instead.",
    },
    "slow_tool": {
        "title": "Make booking slow",
        "what": "The booking takes four seconds to answer.",
        "expect": "The agent fills the gap, then confirms normally.",
    },
}


class WebCallRequest(BaseModel):
    tenant: str = "brasswick"
    fault: str | None = None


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
            "SELECT id, config, chaos FROM ops.tenants WHERE id = %s", (body.tenant,))).fetchone()
        if tenant is None:
            return refuse(404, "unknown_company", "That demo company does not exist.")
        limits = tenant["config"].get("limits", {})
        if body.fault and (body.fault not in FAULTS or not tenant["chaos"]):
            return refuse(400, "unknown_fault", "That fault does not exist for this company.")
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
        # Retell signs this metadata into every tool request of the call, so an armed fault
        # applies to this call only and cannot be added or changed by anything said on it.
        "metadata": {"tenant": tenant["id"], "visitor": visitor[:12],
                     "origin": "injected" if body.fault else "organic",
                     **({"fault": body.fault} if body.fault else {})},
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


# ---------------------------------------------------------------------------------------
# The public feed. Nothing here identifies a caller: no names, no phone numbers, no address,
# no transcript. Booking references and time windows are shown, because they are the claims.
# ---------------------------------------------------------------------------------------

@app.get("/api/v1/faults")
async def faults():
    return [{"id": k, **v} for k, v in FAULTS.items()]


CALLS_SQL = """
SELECT c.call_id, c.tenant_id, c.channel, c.origin, c.fault, c.started_at, c.ended_at, c.created_at,
       c.duration_ms, c.disconnection_reason, c.cost_cents, c.build_hash,
       c.latency #>> '{e2e,p50}' AS e2e_p50, c.extraction ->> 'call_outcome' AS outcome,
       EXISTS (SELECT 1 FROM ledger.reconcile_runs r WHERE r.call_id = c.call_id AND r.ended_at IS NOT NULL
               AND r.error IS NULL) AS checked,
       (SELECT coalesce(jsonb_agg(jsonb_build_object('tool', t.tool, 'code', t.result_code, 'ok', t.ok, 'ms', t.ms)
                                  ORDER BY t.id), '[]'::jsonb)
        FROM ops.tool_calls t WHERE t.call_id = c.call_id) AS tools,
       (SELECT coalesce(jsonb_agg(jsonb_build_object(
                   'kind', cl.kind, 'source', cl.source, 'verdict', v.verdict, 'field', v.field, 'reason', v.reason,
                   'ref', cl.stated ->> 'ref', 'said', cl.stated ->> 'say',
                   'evidence', (SELECT coalesce(jsonb_agg(jsonb_build_object(
                                    'system', e.system, 'found', e.found, 'observed', e.observed) ORDER BY e.id), '[]'::jsonb)
                                FROM ledger.evidence e WHERE e.claim_id = cl.id))
                 ORDER BY v.id), '[]'::jsonb)
        FROM ledger.verdicts v JOIN ledger.claims cl ON cl.id = v.claim_id WHERE v.call_id = c.call_id) AS verdicts,
       (SELECT coalesce(jsonb_agg(jsonb_build_object(
                   'summary', i.summary, 'status', i.status, 'outcome', i.outcome, 'injected', i.injected,
                   'opened_at', i.opened_at, 'closed_at', i.closed_at,
                   'steps', (SELECT coalesce(jsonb_agg(jsonb_build_object('step', s.step, 'at', s.at) ORDER BY s.id), '[]'::jsonb)
                             FROM ops.incident_events s WHERE s.incident_id = i.id))
                 ORDER BY i.id), '[]'::jsonb)
        FROM ops.incidents i WHERE i.call_id = c.call_id) AS incidents
FROM ops.calls c
WHERE (%(origin)s::text IS NULL OR c.origin = %(origin)s)
ORDER BY coalesce(c.started_at, c.created_at) DESC
LIMIT %(limit)s
"""


@app.get("/api/v1/calls")
async def calls(limit: int = 25, origin: str | None = None):
    limit = max(1, min(limit, 100))
    if origin not in (None, "organic", "injected", "simulated"):
        origin = None
    async with pool.connection() as c:
        rows = await (await c.execute(CALLS_SQL, {"limit": limit, "origin": origin})).fetchall()
    for r in rows:
        r["e2e_p50"] = round(float(r["e2e_p50"])) if r["e2e_p50"] else None
        r["cost_cents"] = float(r["cost_cents"]) if r["cost_cents"] is not None else None
    return {"calls": rows}


@app.get("/api/v1/scoreboard")
async def scoreboard():
    """Every number is split by where the call came from, so test traffic never flatters the total."""
    async with pool.connection() as c:
        promises = await (await c.execute(
            """
            SELECT ca.origin, v.verdict, count(*) AS n
            FROM ledger.verdicts v JOIN ops.calls ca ON ca.call_id = v.call_id
            GROUP BY ca.origin, v.verdict ORDER BY ca.origin, v.verdict
            """)).fetchall()
        calls_ = await (await c.execute(
            """
            SELECT origin, count(*) AS calls,
                   round(avg(cost_cents)::numeric, 1) AS avg_cost_cents,
                   round((percentile_cont(0.5) WITHIN GROUP (ORDER BY (latency #>> '{e2e,p50}')::numeric))::numeric) AS e2e_p50_ms,
                   round((percentile_cont(0.95) WITHIN GROUP (ORDER BY (latency #>> '{e2e,p50}')::numeric))::numeric) AS e2e_p95_ms
            FROM ops.calls GROUP BY origin ORDER BY origin
            """)).fetchall()
        tools = await (await c.execute(
            "SELECT count(*) AS n, round((percentile_cont(0.95) WITHIN GROUP (ORDER BY ms))::numeric) AS p95_ms "
            "FROM ops.tool_calls")).fetchone()
        incidents = await (await c.execute(
            """
            SELECT count(*) FILTER (WHERE i.status = 'open') AS open,
                   count(*) FILTER (WHERE i.status = 'repaired') AS repaired,
                   count(*) FILTER (WHERE i.status = 'closed') AS handed_to_person,
                   -- measured from the moment the call ended, not from when the problem was found
                   round(avg(extract(epoch FROM i.closed_at - coalesce(c.ended_at, i.opened_at)))
                         FILTER (WHERE i.status = 'repaired')::numeric, 1) AS avg_seconds_to_repair
            FROM ops.incidents i LEFT JOIN ops.calls c ON c.call_id = i.call_id
            WHERE i.kind <> 'workflow_error'
            """)).fetchone()
        refused = await (await c.execute(
            "SELECT count(*) AS n FROM ops.security_events WHERE kind = 'bad_signature'")).fetchone()
        beat = await (await c.execute(
            "SELECT extract(epoch FROM now() - seen_at)::int AS seconds_ago FROM ledger.heartbeats WHERE source = 'ledger'")).fetchone()
    by_origin: dict = {}
    for p in promises:
        by_origin.setdefault(p["origin"], {})[p["verdict"]] = p["n"]
    for row in calls_:
        for k in ("avg_cost_cents", "e2e_p50_ms", "e2e_p95_ms"):
            row[k] = float(row[k]) if row[k] is not None else None
    return {
        "demo": True,
        "promises": by_origin,
        "calls": calls_,
        "tools": {"calls": tools["n"], "p95_ms": float(tools["p95_ms"]) if tools["p95_ms"] is not None else None},
        "incidents": {k: (float(v) if v is not None and k == "avg_seconds_to_repair" else v) for k, v in incidents.items()},
        "unsigned_requests_refused": refused["n"],
        "checker_last_seen_seconds_ago": beat["seconds_ago"] if beat else None,
    }
