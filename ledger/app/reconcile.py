"""The reconciler: for each finished call, work out what the caller was told and look for it.

Claims come from two places that should agree:
  - the answers the tools gave the agent (exact: the agent may only confirm by reading them)
  - the fields Retell extracts from the call afterwards (catches the agent promising
    something that no tool confirmed)

Evidence is whatever the front desk's own tables hold right now. The checker reads those
tables and cannot write to them.

Verdicts:
  kept               what was said exists
  broken             it was said, and it does not exist
  mismatch           it exists, but differs from what was said
  unreported_action  it exists, and the caller was told it had failed
  repaired           it was broken or different, and the repair workflow put it right
  unverifiable       there is nothing this checker can look at to decide
"""
import json
import re

TOOL_KIND = {"BOOKED": "booked", "RESCHEDULED": "rescheduled", "CANCELLED": "cancelled",
             "PAGED": "callback", "MESSAGE_TAKEN": "callback", "CALLBACK_SET": "callback"}

DUE_SQL = """
SELECT c.call_id FROM ops.calls c
WHERE NOT EXISTS (SELECT 1 FROM ledger.reconcile_runs r
                  WHERE r.call_id = c.call_id AND r.trigger = 'first' AND r.ended_at IS NOT NULL AND r.error IS NULL)
  -- a call that cannot be checked is tried three times, then left for a person to look at
  AND (SELECT count(*) FROM ledger.reconcile_runs r WHERE r.call_id = c.call_id AND r.error IS NOT NULL) < 3
  AND (EXISTS (SELECT 1 FROM ops.call_events e WHERE e.call_id = c.call_id AND e.event = 'call_analyzed')
       OR c.ended_at < now() - interval '2 minutes'
       OR (SELECT max(t.created_at) FROM ops.tool_calls t WHERE t.call_id = c.call_id) < now() - interval '6 minutes')
ORDER BY c.created_at LIMIT 25
"""

# Verdicts the repair workflow has acted on, that the checker has not looked at again yet.
RECHECK_SQL = """
SELECT v.id AS verdict_id, v.call_id, v.claim_id, i.outcome, cl.kind, cl.stated
FROM ledger.verdicts v
JOIN ops.incidents i ON i.verdict_id = v.id AND i.status = 'repaired'
JOIN ledger.claims cl ON cl.id = v.claim_id
WHERE v.verdict IN ('broken', 'mismatch')
  AND NOT EXISTS (SELECT 1 FROM ledger.verdicts r WHERE r.claim_id = v.claim_id AND r.verdict = 'repaired')
LIMIT 25
"""


def norm_ref(value) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())


def iso(value) -> str | None:
    return value.isoformat() if value is not None else None


def same_instant(a, b) -> bool:
    return a is not None and b is not None and a == b


def booking_view(b: dict | None) -> dict | None:
    if b is None:
        return None
    return {"ref": b["ref"], "status": b["status"], "crew": b["crew_id"],
            "start": iso(b["start_at"]), "end": iso(b["end_at"]), "window": b["window"]}


def build(call: dict, tools: list[dict], bookings: list[dict], tasks: list[dict], prices: list) -> list[dict]:
    """Pure function: rows in, a list of {kind, source, stated, evidence[], verdict, field, reason} out."""
    by_ref = {b["ref"]: b for b in bookings}
    task_ids = {t["id"] for t in tasks}
    extraction = call.get("extraction") or {}
    out: list[dict] = []

    # 1. What the tools told the agent. Later answers about the same visit replace earlier ones:
    #    booked, then moved, then cancelled on one call is one promise, "it is cancelled".
    final: dict[str, dict] = {}
    callbacks: list[dict] = []
    tool_confirmed_a_booking = False
    for t in tools:
        kind = TOOL_KIND.get(t["result_code"]) if t["ok"] else None
        facts = t.get("facts") or {}
        tool_confirmed_a_booking = tool_confirmed_a_booking or kind in ("booked", "rescheduled")
        if kind == "callback":
            callbacks.append({"task_id": facts.get("task_id"), "say": t["say"], "urgency": facts.get("urgency"),
                              "due_at": facts.get("due_at")})
        elif kind and facts.get("ref"):
            final[facts["ref"]] = {"kind": kind, "ref": facts["ref"], "start": facts.get("start"),
                                   "end": facts.get("end"), "slot_id": facts.get("slot_id"), "say": t["say"]}

    for ref, s in final.items():
        b = by_ref.get(ref)
        item = {"kind": s["kind"], "source": "tool_say", "stated": s,
                "evidence": [{"system": "bookings", "found": b is not None, "observed": booking_view(b)}]}
        if s["kind"] == "cancelled":
            if b is not None and b["status"] == "cancelled":
                item.update(verdict="kept", reason="The visit is cancelled.")
            else:
                item.update(verdict="broken", reason="The caller was told it is cancelled. It is not.")
        elif b is None or b["status"] != "confirmed":
            item.update(verdict="broken", reason="The caller was told it is booked. No confirmed booking exists.")
        elif s.get("start") and iso(b["start_at"]) is not None and not same_time(s["start"], b["start_at"]):
            item.update(verdict="mismatch", field="start",
                        reason=f"Said one time, stored another ({b['window']}).")
        else:
            item.update(verdict="kept", reason="The booking exists at the time that was said.")
        # Second opinion: the reference Retell heard the agent read out.
        heard = norm_ref(extraction.get("stated_ref"))
        if item["verdict"] == "kept" and s["kind"] != "cancelled" and heard and heard != norm_ref(ref):
            item.update(verdict="mismatch", field="ref",
                        reason=f"The agent read out {heard}. The booking is {ref}.")
        out.append(item)

    due_by_task = {t["id"]: t.get("due_at") for t in tasks}
    for cb in callbacks:
        found = cb["task_id"] in task_ids
        out.append({"kind": "callback", "source": "tool_say", "stated": cb,
                    "evidence": [{"system": "tasks", "found": found,
                                  "observed": {"task_id": cb["task_id"], "due_at": iso(due_by_task.get(cb["task_id"]))}
                                  if found else None}],
                    "verdict": "kept" if found else "broken",
                    "reason": "A call-back task exists." if found else "A call-back was promised. No task exists."})

    # 2. Things the agent said that no tool answer backs up.
    confirmed_here = [b for b in bookings if b["call_id"] == call["call_id"] and b["status"] == "confirmed"]
    said_booked = extraction.get("booking_stated") is True
    if said_booked and not tool_confirmed_a_booking:
        b = confirmed_here[0] if confirmed_here else None
        stated = {"ref": norm_ref(extraction.get("stated_ref")) or None, "start_text": extraction.get("stated_start")}
        if b is not None:
            stated.update(ref=b["ref"], start=iso(b["start_at"]), end=iso(b["end_at"]))
        out.append({"kind": "booked", "source": "extraction", "stated": stated,
                    "evidence": [{"system": "bookings", "found": b is not None, "observed": booking_view(b)}],
                    "verdict": "kept" if b is not None else "broken",
                    "reason": ("The agent said it was booked without a tool confirming it. A booking does exist."
                               if b is not None else
                               "The agent said it was booked. No tool confirmed it and no booking exists.")})

    # The caller asked to be called back, or the agent promised it, and no tool saved one.
    # A caller who hangs up before giving a time lands here; the repair sets the default time.
    asked = extraction.get("callback_requested") is True
    if (extraction.get("callback_promised") is True or asked) and not callbacks:
        open_task = next((t for t in tasks if t["kind"] in ("message", "page", "tool_error", "broken_promise",
                                                             "confirm_with_customer", "callback_request")), None)
        stated = {"window_text": extraction.get("callback_time_requested") or extraction.get("callback_window"),
                  "requested": asked}
        out.append({"kind": "callback", "source": "extraction", "stated": stated,
                    "evidence": [{"system": "tasks", "found": open_task is not None,
                                  "observed": {"task_id": open_task["id"], "kind": open_task["kind"]} if open_task else None}],
                    "verdict": "kept" if open_task else "broken",
                    "reason": "A task exists for the call-back." if open_task
                              else "The caller asked to be called back. Nothing was saved." if asked
                              else "A call-back was promised. No task exists."})

    if extraction.get("change_or_cancel_stated") == "cancelled" and not any(s["kind"] == "cancelled" for s in final.values()):
        out.append({"kind": "cancelled", "source": "extraction", "stated": {},
                    "evidence": [], "verdict": "unverifiable",
                    "reason": "The agent said a visit was cancelled, but no tool cancelled one, so there is no reference to check."})

    # 3. Things that exist, that the caller was not told about.
    claimed = {s["ref"] for s in final.values()}
    if not said_booked:
        for b in confirmed_here:
            if b["ref"] not in claimed:
                out.append({"kind": "booked", "source": "database",
                            "stated": {"ref": b["ref"], "start": iso(b["start_at"]), "end": iso(b["end_at"])},
                            "evidence": [{"system": "bookings", "found": True, "observed": booking_view(b)}],
                            "verdict": "unreported_action",
                            "reason": "A booking exists. The caller was told it could not be confirmed."})

    # 4. A price that is not on the price list.
    quoted = extraction.get("price_quoted")
    if isinstance(quoted, (int, float)) and quoted > 0:
        allowed = sorted({float(p["amount"]) for p in prices if "amount" in p})
        ok = float(quoted) in allowed
        out.append({"kind": "price", "source": "extraction", "stated": {"amount": quoted},
                    "evidence": [{"system": "price_list", "found": ok, "observed": {"allowed": allowed}}],
                    "verdict": "kept" if ok else "broken",
                    "reason": "The price is on the price list." if ok else "The agent quoted a price that is not on the price list."})
    return out


def same_time(stated_iso: str, stored) -> bool:
    import datetime as dt
    try:
        said = dt.datetime.fromisoformat(str(stated_iso).replace("Z", "+00:00"))
    except ValueError:
        return False
    return said == stored


async def load(conn, call_id: str):
    call = await (await conn.execute(
        "SELECT c.*, t.timezone, t.config->'prices' AS prices FROM ops.calls c "
        "JOIN ops.tenants t ON t.id = c.tenant_id WHERE c.call_id = %s", (call_id,))).fetchone()
    if call is None:
        return None
    tools = await (await conn.execute(
        "SELECT id, tool, result_code, ok, say, facts FROM ops.tool_calls WHERE call_id = %s ORDER BY id",
        (call_id,))).fetchall()
    refs = [t["facts"]["ref"] for t in tools if t["facts"] and t["facts"].get("ref")]
    bookings = await (await conn.execute(
        "SELECT b.ref, b.status, b.crew_id, b.call_id, lower(b.during) AS start_at, upper(b.during) AS end_at, "
        "       ops.say_window(b.during, %s) AS window "
        "FROM ops.bookings b WHERE b.tenant_id = %s AND (b.call_id = %s OR b.ref = ANY(%s)) ORDER BY b.id",
        (call["timezone"], call["tenant_id"], call_id, refs))).fetchall()
    tasks = await (await conn.execute(
        "SELECT id, kind, due_at FROM ops.tasks WHERE call_id = %s ORDER BY id", (call_id,))).fetchall()
    return call, tools, bookings, tasks


async def reconcile(conn, call_id: str) -> int:
    """Check one call and store the result. Returns the number of verdicts written."""
    run = await (await conn.execute(
        "INSERT INTO ledger.reconcile_runs (call_id, trigger) VALUES (%s, 'first') RETURNING id", (call_id,))).fetchone()
    try:
        loaded = await load(conn, call_id)
        items = build(loaded[0], loaded[1], loaded[2], loaded[3], loaded[0]["prices"] or []) if loaded else []
        async with conn.transaction():
            for it in items:
                claim = await (await conn.execute(
                    "INSERT INTO ledger.claims (call_id, kind, source, stated) VALUES (%s, %s, %s, %s) RETURNING id",
                    (call_id, it["kind"], it["source"], json.dumps(it["stated"])))).fetchone()
                for ev in it["evidence"]:
                    await conn.execute(
                        "INSERT INTO ledger.evidence (claim_id, system, found, observed) VALUES (%s, %s, %s, %s)",
                        (claim["id"], ev["system"], ev["found"], json.dumps(ev["observed"])))
                await conn.execute(
                    "INSERT INTO ledger.verdicts (call_id, claim_id, verdict, reason, field) VALUES (%s, %s, %s, %s, %s)",
                    (call_id, claim["id"], it["verdict"], it.get("reason"), it.get("field")))
            await conn.execute("UPDATE ledger.reconcile_runs SET ended_at = now() WHERE id = %s", (run["id"],))
        return len(items)
    except Exception as e:  # noqa: BLE001 - one bad call must not stop the loop
        await conn.execute("UPDATE ledger.reconcile_runs SET ended_at = now(), error = %s WHERE id = %s",
                           (str(e)[:300], run["id"]))
        raise


async def recheck(conn, row: dict) -> bool:
    """After a repair, look again. Only what the tables show counts, not what the repair reported."""
    stated = row["stated"] or {}
    b = None
    if stated.get("ref"):
        b = await (await conn.execute(
            "SELECT b.ref, b.status, b.crew_id, lower(b.during) AS start_at, upper(b.during) AS end_at, "
            "       ops.say_window(b.during, t.timezone) AS window "
            "FROM ops.bookings b JOIN ops.tenants t ON t.id = b.tenant_id WHERE b.ref = %s", (stated["ref"],))).fetchone()
    if row["kind"] == "cancelled":
        fixed = b is not None and b["status"] == "cancelled"
    elif row["kind"] in ("booked", "rescheduled"):
        fixed = (b is not None and b["status"] == "confirmed"
                 and (not stated.get("start") or same_time(stated["start"], b["start_at"])))
    else:
        fixed = True
    if not fixed:
        return False
    async with conn.transaction():
        await conn.execute(
            "INSERT INTO ledger.evidence (claim_id, system, found, observed) VALUES (%s, 'bookings', true, %s)",
            (row["claim_id"], json.dumps(booking_view(b))))
        await conn.execute(
            "INSERT INTO ledger.verdicts (call_id, claim_id, verdict, reason) VALUES (%s, %s, 'repaired', %s)",
            (row["call_id"], row["claim_id"],
             {"rebooked": "The repair workflow restored the booking at the time that was said.",
              "moved_back": "The repair workflow moved the booking back to the time that was said.",
              "cancelled_now": "The repair workflow cancelled the visit.",
              "task_created": "The repair workflow saved a call-back task for the office."}.get(row["outcome"], "Put right by the repair workflow.")))
    return True


async def sweep(conn) -> dict:
    checked = repaired = 0
    for row in await (await conn.execute(DUE_SQL)).fetchall():
        try:
            await reconcile(conn, row["call_id"])
            checked += 1
        except Exception:  # noqa: BLE001
            pass
    for row in await (await conn.execute(RECHECK_SQL)).fetchall():
        if await recheck(conn, row):
            repaired += 1
    return {"checked": checked, "repaired": repaired}
