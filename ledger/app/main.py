"""The ledger: the independent checker. It reads the front desk's data and never writes to it.

So far: a health check, a heartbeat, the first public numbers, and the gate that starts
browser calls. The reconciler, call QA and live feed are added on later nights.
"""
import asyncio
import base64
import contextlib
import datetime as dt
import hashlib
import json
import hmac
import logging
import os
import re
import time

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
RETELL_REGISTER_URL = "https://api.retellai.com/v2/register-phone-call"
RETELL_SIP_HOST = "sip.retellai.com"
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
    lead: str | None = None          # token from the "call me back" form


def refuse(status: int, error: str, message: str) -> JSONResponse:
    return JSONResponse({"error": error, "message": message}, status_code=status)


def day_hash(who: str) -> str:
    """A hash that is the same for one caller for one day. What it was made from is not kept."""
    day = dt.datetime.now(dt.timezone.utc).date().isoformat()
    salt = os.environ.get("VISITOR_SALT") or os.environ["LEDGER_DATABASE_URL"]
    return hashlib.sha256(f"{day}|{who}|{salt}".encode()).hexdigest()[:24]


def visitor_id(request: Request) -> str:
    """One connection for one day. The address itself is not kept."""
    ip = (request.headers.get("cf-connecting-ip")
          or request.headers.get("x-forwarded-for", "").split(",")[0].strip()
          or (request.client.host if request.client else "unknown"))
    return day_hash(ip)


async def create_retell_web_call(api_key: str, payload: dict) -> httpx.Response:
    async with httpx.AsyncClient(timeout=10) as http:
        return await http.post(RETELL_WEB_CALL_URL, json=payload,
                               headers={"Authorization": f"Bearer {api_key}"})


def agent_for(tenant: str) -> str:
    """RETELL_AGENTS is "company=agent_id,company=agent_id", written by `make agent-deploy`.
    RETELL_AGENT_ID alone still works for the first company."""
    agents = dict(pair.split("=", 1) for pair in os.environ.get("RETELL_AGENTS", "").split(",") if "=" in pair)
    if tenant in agents:
        return agents[tenant].strip()
    if tenant == os.environ.get("DEFAULT_TENANT", "brasswick"):
        return os.environ.get("RETELL_AGENT_ID", "").strip()
    return ""


def phone_for(tenant: str) -> str | None:
    """PHONE_NUMBERS is "company=+16145550100,company=+1...": the number a caller dials for
    each demo company, if it has one. Shown on the page; nothing else reads it."""
    numbers = dict(pair.split("=", 1) for pair in os.environ.get("PHONE_NUMBERS", "").split(",") if "=" in pair)
    return numbers.get(tenant, "").strip() or None


USED_TODAY_SQL = """
SELECT count(*) FILTER (WHERE visitor = %s) AS mine, count(*) AS everyone,
       (SELECT coalesce(sum(cost_cents), 0) FROM ops.calls
        WHERE coalesce(started_at, created_at) >= date_trunc('day', now())) AS spent_cents
FROM ledger.web_calls WHERE outcome = 'started' AND created_at >= date_trunc('day', now())
"""


async def line_closed(c, limits: dict, visitor: str | None = None) -> str | None:
    """Why a new call may not start now: visitor_limit, daily_limit or daily_budget. None if it may.
    The budget is what the voice platform has charged for today's calls so far, so it trails
    a call that is still running by that call's cost."""
    used = await (await c.execute(USED_TODAY_SQL, (visitor,))).fetchone()
    if visitor is not None and used["mine"] >= limits.get("calls_per_caller_per_day", 3):
        return "visitor_limit"
    if used["everyone"] >= limits.get("calls_per_day", 60):
        return "daily_limit"
    budget = limits.get("daily_budget_usd")
    if budget is not None and float(used["spent_cents"]) >= float(budget) * 100:
        return "daily_budget"
    return None


CLOSED_MESSAGE = {
    "visitor_limit": "You have used today's test calls from this connection. Try again tomorrow.",
    "daily_limit": "The demo line has reached today's call limit. It opens again tomorrow.",
    "daily_budget": "The demo line has used today's budget. It opens again tomorrow.",
}


@app.post("/api/v1/web-call")
async def web_call(body: WebCallRequest, request: Request):
    api_key = os.environ.get("RETELL_API_KEY", "").strip()
    if not api_key:
        return refuse(503, "calls_off", "Browser calls are not switched on yet.")

    visitor = visitor_id(request)
    async with pool.connection() as c:
        tenant = await (await c.execute(
            "SELECT id, name, config, chaos FROM ops.tenants WHERE id = %s", (body.tenant,))).fetchone()
        if tenant is None:
            return refuse(404, "unknown_company", "That demo company does not exist.")
        agent_id = agent_for(tenant["id"])
        if not agent_id:
            return refuse(503, "calls_off", f"Calls to {tenant['name']} are not switched on yet.")
        limits = tenant["config"].get("limits", {})
        if body.fault and (body.fault not in FAULTS or not tenant["chaos"]):
            return refuse(400, "unknown_fault", "That fault does not exist for this company.")
        lead = None
        if body.lead:
            lead = await (await c.execute(
                "SELECT l.token, l.issue FROM ops.leads l WHERE l.token = %s AND l.tenant_id = %s AND l.call_id IS NULL "
                "AND l.created_at > now() - interval '10 minutes' "
                "AND NOT EXISTS (SELECT 1 FROM ledger.web_calls w WHERE w.lead = l.token AND w.outcome = 'started')",
                (body.lead, tenant["id"]))).fetchone()
            if lead is None:
                return refuse(400, "unknown_lead", "That call-back request has expired. Send the form again.")
        closed = await line_closed(c, limits, visitor)
        if closed:
            return refuse(429, closed, CLOSED_MESSAGE[closed])
        # Count the call before it is created, so two clicks at once cannot both slip under a limit.
        row = await (await c.execute(
            "INSERT INTO ledger.web_calls (tenant_id, visitor, outcome, lead) VALUES (%s, %s, 'started', %s) RETURNING id",
            (tenant["id"], visitor, lead["token"] if lead else None))).fetchone()

    variables = dict(tenant["config"].get("agent_vars", {}))
    variables["build_hash"] = os.environ.get("BUILD_HASH", "dev")
    if lead:
        # The reason comes from a fixed list on the form, never from anything the visitor typed.
        variables["greeting"] = f"Hi, this is {tenant['name']} calling you back about {lead['issue']}."
        variables["lead_note"] = (f"You are calling the customer back. They filled in the website form a moment ago "
                                  f"and asked for a call about: {lead['issue']}. They did not ring you.")
    payload = {
        "agent_id": agent_id,
        # Retell signs this metadata into every tool request of the call, so an armed fault
        # applies to this call only and cannot be added or changed by anything said on it.
        "metadata": {"tenant": tenant["id"], "visitor": visitor[:12],
                     "origin": "injected" if body.fault else "organic",
                     **({"fault": body.fault} if body.fault else {}),
                     **({"lead": lead["token"]} if lead else {})},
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
# Phone calls. When a call arrives on a company's number, the voice platform asks here
# before it answers. The same limits as browser calls are applied, and the answer says which
# agent takes the call and which company facts it gets. The caller's number is used once,
# to count calls per caller per day, and only a hash of it is kept.
# ---------------------------------------------------------------------------------------

def signed_by_retell(raw: bytes, header: str, key: str) -> bool:
    """X-Retell-Signature is "v=<ms timestamp>,d=<hex>": HMAC-SHA256 of the raw body followed
    by the timestamp, with the API key as the secret. Older than five minutes is refused."""
    m = re.fullmatch(r"v=(\d+),d=([0-9a-f]{64})", header or "")
    if not m or not key or abs(time.time() * 1000 - int(m[1])) > 5 * 60 * 1000:
        return False
    expected = hmac.new(key.encode(), raw + m[1].encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, m[2])


def tenant_for_number(number: str | None) -> str:
    """Which company a dialled number belongs to (PHONE_NUMBERS), else the first company."""
    for pair in os.environ.get("PHONE_NUMBERS", "").split(","):
        tenant, _, listed = pair.partition("=")
        if number and listed.strip() == number.strip():
            return tenant.strip()
    return os.environ.get("DEFAULT_TENANT", "brasswick")


async def admit_phone_call(tenant_id: str, caller: str, call_id: str | None) -> dict | None:
    """Count the call against the limits. Returns what the agent needs, or None to turn it away."""
    # A withheld or malformed number cannot be told apart from the next one, so every such
    # caller shares one day's allowance instead of each getting a fresh one.
    visitor = day_hash("phone|" + (caller if re.fullmatch(r"\+\d{7,15}", caller or "") else "withheld"))
    async with pool.connection() as c:
        tenant = await (await c.execute(
            "SELECT id, name, config FROM ops.tenants WHERE id = %s", (tenant_id,))).fetchone()
        agent_id = agent_for(tenant["id"]) if tenant else ""
        if not agent_id:
            return None
        limits = tenant["config"].get("limits", {})
        closed = await line_closed(c, limits, visitor)
        if closed:
            log.warning("phone call turned away (%s) for %s", closed, tenant["id"])
            return None
        row = await (await c.execute(
            "INSERT INTO ledger.web_calls (tenant_id, visitor, outcome, call_id) VALUES (%s, %s, 'started', %s) RETURNING id",
            (tenant["id"], visitor, call_id))).fetchone()
    variables = dict(tenant["config"].get("agent_vars", {}))
    variables["build_hash"] = os.environ.get("BUILD_HASH", "dev")
    return {"agent_id": agent_id, "variables": variables, "row": row["id"],
            "metadata": {"tenant": tenant["id"], "visitor": visitor[:12], "origin": "organic"}}


@app.post("/api/v1/inbound-call")
async def inbound_call(request: Request):
    """The voice platform's inbound webhook for a number it holds."""
    raw = await request.body()
    if not signed_by_retell(raw, request.headers.get("x-retell-signature", ""),
                            os.environ.get("RETELL_API_KEY", "").strip()):
        return refuse(401, "bad_signature", "This request was not signed by the voice platform.")
    try:
        inbound = json.loads(raw).get("call_inbound") or {}
    except (ValueError, AttributeError):
        return refuse(400, "bad_body", "The request could not be read.")
    admitted = await admit_phone_call(tenant_for_number(inbound.get("to_number")),
                                      str(inbound.get("from_number") or ""), inbound.get("call_id"))
    if admitted is None:
        return {"call_inbound": {"reject": True}}
    return {"call_inbound": {"override_agent_id": admitted["agent_id"],
                             "dynamic_variables": admitted["variables"], "metadata": admitted["metadata"]}}


# ---------------------------------------------------------------------------------------
# A phone number without a carrier contract: LiveKit Cloud's free plan includes one US number.
# A call to it lands in a LiveKit room and LiveKit tells us (a signed webhook). We apply the
# limits, register the call with the voice platform, and ask LiveKit to dial the platform's
# SIP address into the same room. The two legs then hear each other. When either leg leaves,
# the room is closed so the other is hung up. The caller's number is never sent on.
# Needs LIVEKIT_URL, LIVEKIT_API_KEY and LIVEKIT_API_SECRET; without them this answers 503.
# ---------------------------------------------------------------------------------------

BRIDGE_IDENTITY = "front-desk"
bridged: dict = {}          # LiveKit participant sid -> time, so a webhook sent twice dials once


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def jwt_sign(claims: dict, secret: str) -> str:
    head = _b64url(b'{"alg":"HS256","typ":"JWT"}') + "." + _b64url(json.dumps(claims, separators=(",", ":")).encode())
    return head + "." + _b64url(hmac.new(secret.encode(), head.encode(), hashlib.sha256).digest())


def jwt_claims(token: str, secret: str) -> dict | None:
    """The claims of an HS256 token signed with `secret` and not expired, else None."""
    try:
        head, body, sig = token.removeprefix("Bearer ").strip().split(".")
        expected = _b64url(hmac.new(secret.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest())
        if not secret or not hmac.compare_digest(expected, sig):
            return None
        if json.loads(base64.urlsafe_b64decode(head + "=" * (-len(head) % 4))).get("alg") != "HS256":
            return None
        claims = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        return claims if float(claims.get("exp", 0)) > time.time() - 30 else None
    except (ValueError, TypeError, AttributeError):
        return None


def livekit_settings() -> tuple[str, str, str]:
    url = os.environ.get("LIVEKIT_URL", "").strip().rstrip("/")
    url = re.sub(r"^ws(s?)://", r"http\1://", url)
    return url, os.environ.get("LIVEKIT_API_KEY", "").strip(), os.environ.get("LIVEKIT_API_SECRET", "").strip()


async def livekit_call(path: str, body: dict, room: str) -> httpx.Response:
    url, key, secret = livekit_settings()
    now = int(time.time())
    token = jwt_sign({"iss": key, "sub": "", "nbf": now - 10, "exp": now + 600,
                      "video": {"roomCreate": True, "roomAdmin": True, "room": room}, "sip": {"call": True}}, secret)
    async with httpx.AsyncClient(timeout=10) as http:
        return await http.post(f"{url}/twirp/{path}", json=body, headers={"Authorization": f"Bearer {token}"})


async def register_retell_phone_call(api_key: str, payload: dict) -> httpx.Response:
    async with httpx.AsyncClient(timeout=10) as http:
        return await http.post(RETELL_REGISTER_URL, json=payload, headers={"Authorization": f"Bearer {api_key}"})


async def close_room(room: str) -> None:
    with contextlib.suppress(Exception):
        await livekit_call("livekit.RoomService/DeleteRoom", {"room": room}, room)


def e164(number: str | None) -> str:
    digits = re.sub(r"\D", "", number or "")
    return "+" + digits if digits else ""


@app.post("/api/v1/livekit")
async def livekit_event(request: Request):
    url, key, secret = livekit_settings()
    api_key = os.environ.get("RETELL_API_KEY", "").strip()
    if not (url and key and secret and api_key):
        return refuse(503, "phone_off", "The phone bridge is not switched on.")
    raw = await request.body()
    claims = jwt_claims(request.headers.get("authorization", ""), secret)
    digest = base64.b64encode(hashlib.sha256(raw).digest()).decode()
    if not claims or claims.get("iss") != key or not hmac.compare_digest(str(claims.get("sha256", "")), digest):
        return refuse(401, "bad_signature", "This request was not signed by the phone bridge.")
    try:
        event = json.loads(raw)
        room, who = (event.get("room") or {}).get("name"), event.get("participant") or {}
    except (ValueError, AttributeError):
        return refuse(400, "bad_body", "The request could not be read.")
    if not room or who.get("kind") != "SIP":
        return {"ok": True, "did": "nothing"}
    if event.get("event") == "participant_left":
        await close_room(room)                     # one side hung up: hang up the other
        return {"ok": True, "did": "closed"}
    if event.get("event") != "participant_joined" or who.get("identity") == BRIDGE_IDENTITY:
        return {"ok": True, "did": "nothing"}
    for sid in [k for k, at in bridged.items() if at < time.time() - 3600]:
        bridged.pop(sid, None)
    if who.get("sid") in bridged:
        return {"ok": True, "did": "already"}
    bridged[who.get("sid")] = time.time()

    attrs = who.get("attributes") or {}
    dialled = e164(attrs.get("sip.trunkPhoneNumber"))
    admitted = await admit_phone_call(tenant_for_number(dialled), e164(attrs.get("sip.phoneNumber")), None)
    if admitted is None:
        await close_room(room)
        return {"ok": True, "did": "turned_away"}
    try:
        r = await register_retell_phone_call(api_key, {
            "agent_id": admitted["agent_id"], "direction": "inbound", **({"to_number": dialled} if dialled else {}),
            "metadata": admitted["metadata"], "retell_llm_dynamic_variables": admitted["variables"]})
        call_id = r.json().get("call_id") if r.status_code < 300 else None
        status = r.status_code
    except Exception:
        log.exception("could not reach the voice platform")
        call_id, status = None, 0
    joined = None
    if call_id:
        with contextlib.suppress(Exception):
            joined = await livekit_call("livekit.SIP/CreateSIPParticipant", {
                "trunk": {"hostname": RETELL_SIP_HOST, "transport": "SIP_TRANSPORT_TCP"},
                "sip_call_to": call_id, "sip_number": dialled or "+10000000000", "room_name": room,
                "participant_identity": BRIDGE_IDENTITY, "participant_name": "Front desk",
                "krisp_enabled": False, "wait_until_answered": False}, room)
    ok = joined is not None and joined.status_code < 300
    async with pool.connection() as c:
        await c.execute("UPDATE ledger.web_calls SET call_id = %s, outcome = %s WHERE id = %s",
                        (call_id, "started" if ok else f"failed_{status if not call_id else 'bridge'}", admitted["row"]))
    if not ok:
        log.warning("phone bridge failed: platform %s, bridge %s", status,
                    joined.text[:300] if joined is not None else "no answer")
        await close_room(room)
        return {"ok": True, "did": "failed"}
    return {"ok": True, "did": "bridged", "call_id": call_id}


# ---------------------------------------------------------------------------------------
# The public feed. Nothing here identifies a caller: no names, no phone numbers, no address,
# no transcript. Booking references and time windows are shown, because they are the claims.
# ---------------------------------------------------------------------------------------

@app.get("/api/v1/faults")
async def faults():
    return [{"id": k, **v} for k, v in FAULTS.items()]


CALLS_SQL = """
SELECT c.call_id, c.tenant_id, (SELECT t.name FROM ops.tenants t WHERE t.id = c.tenant_id) AS company,
       c.channel, c.origin, c.fault, c.started_at, c.ended_at, c.created_at,
       c.duration_ms, c.disconnection_reason, c.cost_cents, c.build_hash,
       -- what the voice platform says it charged, line by line, from the last event that carried it
       (SELECT e.payload #> '{call_cost,product_costs}' FROM ops.call_events e
        WHERE e.call_id = c.call_id AND e.event IN ('call_ended', 'call_analyzed')
          AND jsonb_typeof(e.payload #> '{call_cost,product_costs}') = 'array'
        ORDER BY e.id DESC LIMIT 1) AS cost_parts,
       c.latency #>> '{e2e,p50}' AS e2e_p50, c.extraction ->> 'call_outcome' AS outcome,
       EXISTS (SELECT 1 FROM ledger.reconcile_runs r WHERE r.call_id = c.call_id AND r.ended_at IS NOT NULL
               AND r.error IS NULL) AS checked,
       (SELECT coalesce(jsonb_agg(jsonb_build_object('tool', t.tool, 'code', t.result_code, 'ok', t.ok, 'ms', t.ms)
                                  ORDER BY t.id), '[]'::jsonb)
        FROM ops.tool_calls t WHERE t.call_id = c.call_id) AS tools,
       -- the call-back the caller asked for, if any: when, in the company's own time
       (SELECT jsonb_build_object('due_at', k.due_at, 'when', ops.say_moment(k.due_at, tn.timezone),
                                  'done', k.done_at IS NOT NULL,
                                  'time_given', EXISTS (SELECT 1 FROM ops.tool_calls t WHERE t.call_id = c.call_id
                                                        AND t.result_code = 'CALLBACK_SET'
                                                        AND (t.facts ->> 'time_given')::boolean))
        FROM ops.tasks k JOIN ops.tenants tn ON tn.id = k.tenant_id
        WHERE k.call_id = c.call_id AND k.kind = 'callback_request' ORDER BY k.id DESC LIMIT 1) AS callback,
       (SELECT coalesce(jsonb_agg(jsonb_build_object(
                   'kind', cl.kind, 'source', cl.source, 'verdict', v.verdict, 'field', v.field, 'reason', v.reason,
                   'ref', cl.stated ->> 'ref', 'said', cl.stated ->> 'say', 'asked', (cl.stated ->> 'requested')::boolean,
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


def cost_parts(raw) -> list:
    """Retell's own cost lines for one call: [{product, cents, cents_per_minute}]. Its unit
    price is in cents per second."""
    out = []
    for p in raw or []:
        try:
            out.append({"product": str(p["product"]), "cents": round(float(p["cost"]), 2),
                        "cents_per_minute": round(float(p["unit_price"]) * 60, 2)})
        except (KeyError, TypeError, ValueError):
            continue
    return out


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
        r["cost_parts"] = cost_parts(r["cost_parts"])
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
        mirror = await (await c.execute(
            """
            SELECT (SELECT count(*) FROM ops.outbox WHERE status = 'pending') AS waiting,
                   (SELECT count(*) FROM ops.outbox WHERE status = 'done') AS mirrored,
                   (SELECT count(*) FROM ops.outbox WHERE status = 'dead') AS dead,
                   (SELECT extract(epoch FROM now() - max(ended_at))::int FROM ops.sync_log WHERE job = 'drift' AND ok)
                       AS last_drift_check_seconds_ago
            """)).fetchone()
        activity = await (await c.execute(
            """
            SELECT (SELECT extract(epoch FROM now() - max(coalesce(ended_at, started_at, created_at)))::int
                    FROM ops.calls WHERE origin <> 'simulated') AS last_call_seconds_ago,
                   (SELECT extract(epoch FROM now() - max(created_at))::int FROM ops.tool_calls) AS last_request_seconds_ago,
                   (SELECT extract(epoch FROM now() - max(created_at))::int FROM ledger.verdicts) AS last_check_seconds_ago,
                   (SELECT count(*) FROM ops.bookings WHERE status = 'confirmed' AND upper(during) > now()) AS visits_ahead,
                   (SELECT count(*) FROM public.schema_migrations) AS migrations
            """)).fetchone()
        leads = await (await c.execute(
            "SELECT count(*) FILTER (WHERE ring_ms IS NOT NULL) AS called_back, "
            "round((percentile_cont(0.5) WITHIN GROUP (ORDER BY ring_ms) / 1000.0)::numeric, 1) AS median_seconds_to_ring "
            "FROM ops.leads")).fetchone()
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
        "mirror": {**mirror, "target": "google" if os.environ.get("MIRROR_URL", "").startswith("https://script.google") else "stand-in",
                   "calendar_url": os.environ.get("MIRROR_CALENDAR_URL") or None,
                   "sheet_url": os.environ.get("MIRROR_SHEET_URL") or None},
        "leads": {"called_back": leads["called_back"],
                  "median_seconds_to_ring": float(leads["median_seconds_to_ring"]) if leads["median_seconds_to_ring"] is not None else None},
        "checker_last_seen_seconds_ago": beat["seconds_ago"] if beat else None,
        "activity": {**activity, "voice_on": bool(os.environ.get("RETELL_API_KEY", "").strip())},
    }


@app.get("/api/v1/companies")
async def companies():
    """The made-up companies this front desk answers for, and what the page needs to offer a call."""
    async with pool.connection() as c:
        rows = await (await c.execute(
            "SELECT id, name, chaos, config->'services' AS services, config->>'demo_notice' AS demo_notice, "
            "(SELECT coalesce(array_agg(z.zip ORDER BY z.zip), '{}') FROM ops.service_zips z WHERE z.tenant_id = id) AS zips, "
            "config->>'page_hint' AS hint, config->'limits' AS limits FROM ops.tenants ORDER BY (id <> %s), id",
            (os.environ.get("DEFAULT_TENANT", "brasswick"),))).fetchall()
        # "resting" is why nobody can start a call right now (today's call limit or budget), if so.
        resting = {r["id"]: await line_closed(c, r["limits"] or {}) for r in rows}
    has_key = bool(os.environ.get("RETELL_API_KEY", "").strip())
    return [{"id": r["id"], "name": r["name"], "services": r["services"], "zips": r["zips"], "demo_notice": r["demo_notice"],
             "hint": r["hint"], "faults": r["chaos"], "calls_on": has_key and bool(agent_for(r["id"])),
             "phone": phone_for(r["id"]), "max_call_seconds": (r["limits"] or {}).get("max_call_seconds", 240),
             "calls_per_caller_per_day": (r["limits"] or {}).get("calls_per_caller_per_day", 3),
             "resting": CLOSED_MESSAGE.get(resting[r["id"]])} for r in rows]


SCHEDULE_SQL = """
SELECT b.ref, b.crew_id AS crew, b.job_type, b.status,
       to_char(lower(b.during) AT TIME ZONE t.timezone, 'YYYY-MM-DD') AS date,
       to_char(lower(b.during) AT TIME ZONE t.timezone, 'HH24:MI') AS start,
       coalesce(c.origin, 'organic') AS origin, c.channel,
       extract(epoch FROM now() - b.created_at)::int AS booked_seconds_ago,
       (SELECT o.status FROM ops.outbox o WHERE o.booking_id = b.id AND o.kind = 'calendar'
        ORDER BY o.id DESC LIMIT 1) AS calendar
FROM ops.bookings b JOIN ops.tenants t ON t.id = b.tenant_id
LEFT JOIN ops.calls c ON c.call_id = b.call_id
WHERE b.tenant_id = %(tenant)s AND b.status <> 'cancelled'
  AND lower(b.during) >= (%(start)s::date)::timestamp AT TIME ZONE t.timezone
  AND lower(b.during) <  (%(start)s::date + 7)::timestamp AT TIME ZONE t.timezone
ORDER BY lower(b.during), b.crew_id
"""


@app.get("/api/v1/schedule")
async def schedule(tenant: str | None = None, start: str | None = None):
    """One week of a company's visits, as the database holds them. No names, addresses or numbers."""
    tenant = tenant or os.environ.get("DEFAULT_TENANT", "brasswick")
    async with pool.connection() as c:
        t = await (await c.execute(
            "SELECT id, name, timezone, config->'hours' AS hours, config->'closed_dates' AS closed, "
            "coalesce((config->>'window_minutes')::int, 120) AS window_minutes, "
            "(now() AT TIME ZONE timezone) AS local_now FROM ops.tenants WHERE id = %s", (tenant,))).fetchone()
        if not t:
            return JSONResponse({"message": "No such company."}, status_code=404)
        today = t["local_now"].date()
        try:
            first = dt.date.fromisoformat(start) if start else today
        except ValueError:
            first = today
        first -= dt.timedelta(days=first.weekday())          # weeks run Monday to Sunday
        crews = await (await c.execute(
            "SELECT id, name FROM ops.crews WHERE tenant_id = %s AND active ORDER BY id", (tenant,))).fetchall()
        visits = await (await c.execute(SCHEDULE_SQL, {"tenant": tenant, "start": first})).fetchall()
    closed = {d.get("date"): d.get("name") for d in (t["closed"] or []) if isinstance(d, dict)}
    win = dt.timedelta(minutes=t["window_minutes"])
    days = []
    for n in range(7):
        day = first + dt.timedelta(days=n)
        hours = (t["hours"] or {}).get(day.strftime("%a").lower())
        slots = []
        if hours and day.isoformat() not in closed:
            at = dt.datetime.combine(day, dt.time.fromisoformat(hours[0]))
            close = dt.datetime.combine(day, dt.time.fromisoformat(hours[1]))
            while at + win <= close:
                slots.append({"start": at.strftime("%H:%M"), "end": (at + win).strftime("%H:%M"),
                              "past": at < t["local_now"],
                              "visits": [v for v in visits if v["date"] == day.isoformat() and v["start"] == at.strftime("%H:%M")]})
                at += win
        days.append({"date": day.isoformat(), "today": day == today, "open": hours if slots else None,
                     "closed_for": closed.get(day.isoformat()), "slots": slots})
    return {"tenant": t["id"], "name": t["name"], "timezone": t["timezone"], "week_start": first.isoformat(),
            "this_week": first <= today < first + dt.timedelta(days=7),
            "window_minutes": t["window_minutes"], "crews": crews, "days": days,
            "visits": len(visits),
            "calendar": {"target": "google" if os.environ.get("MIRROR_URL", "").startswith("https://script.google") else "stand-in",
                         "url": os.environ.get("MIRROR_CALENDAR_URL") or None}}


# ---------------------------------------------------------------------------------------
# The stand-in mirror. When no Google account is connected, the mirror workflow talks to this
# instead. It speaks the same three actions as mirror/google_apps_script.js, so the mirror and
# drift workflows are identical either way. Caddy does not route this path: it is reachable
# only from inside the Docker network.
# ---------------------------------------------------------------------------------------

class MirrorRequest(BaseModel):
    action: str
    tenant: str
    kind: str | None = None
    ref: str | None = None
    status: str | None = None
    start: str | None = None
    end: str | None = None
    crew: str | None = None
    job_type: str | None = None
    zip: str | None = None
    title: str | None = None


@app.post("/standin-mirror")
async def standin_mirror(body: MirrorRequest, secret: str = ""):
    expected = os.environ.get("MIRROR_SECRET", "")
    if not expected or not hmac.compare_digest(secret, expected):
        return JSONResponse(status_code=401, content={"ok": False, "error": "unauthorized"})
    async with pool.connection() as c:
        if body.action == "list":
            rows = await (await c.execute(
                "SELECT kind, external_id, ref, data FROM ledger.standin_mirror WHERE tenant_id = %s ORDER BY updated_at",
                (body.tenant,))).fetchall()
            return {"ok": True,
                    "calendar": [{"external_id": r["external_id"], "ref": r["ref"], "start": r["data"].get("start"),
                                  "end": r["data"].get("end"), "title": r["data"].get("title")}
                                 for r in rows if r["kind"] == "calendar"],
                    "sheet": [{"ref": r["ref"], "status": r["data"].get("status"), "start": r["data"].get("start")}
                              for r in rows if r["kind"] == "sheet"]}
        if body.kind not in ("calendar", "sheet") or not body.ref:
            return JSONResponse(status_code=400, content={"ok": False, "error": "kind and ref are required"})
        external_id = f"standin-{body.kind}-{body.ref}"
        if body.action == "delete":
            await c.execute("DELETE FROM ledger.standin_mirror WHERE kind = %s AND tenant_id = %s AND external_id = %s",
                            (body.kind, body.tenant, external_id))
            return {"ok": True, "external_id": external_id, "readback": {"ref": body.ref, "status": "cancelled"}}
        if body.action == "upsert":
            data = body.model_dump(exclude={"action", "tenant", "kind"})
            await c.execute(
                "INSERT INTO ledger.standin_mirror (kind, tenant_id, external_id, ref, data) VALUES (%s, %s, %s, %s, %s) "
                "ON CONFLICT (kind, tenant_id, external_id) DO UPDATE SET data = EXCLUDED.data, updated_at = now()",
                (body.kind, body.tenant, external_id, body.ref, json.dumps(data)))
            back = await (await c.execute(
                "SELECT ref, data FROM ledger.standin_mirror WHERE kind = %s AND tenant_id = %s AND external_id = %s",
                (body.kind, body.tenant, external_id))).fetchone()                    # read it back, do not echo the request
            return {"ok": True, "external_id": external_id,
                    "readback": {"ref": back["ref"], "status": back["data"].get("status"), "start": back["data"].get("start")}}
    return JSONResponse(status_code=400, content={"ok": False, "error": "unknown action"})
