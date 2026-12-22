"""Play difficult callers against the deployed front-desk script and check what it did.

    python scripts/evals.py                       every caller, three times each
    python scripts/evals.py --runs 1 --only smells_gas,wrong_number
    python scripts/evals.py --list                the callers and their rules, nothing sent

Each caller in evals/callers.yaml is a brief for a simulated caller and the rules a good call
must meet. The voice platform (Retell) plays the caller with a model, in text, against the
same script and tool definitions the live agent uses. The booking tools are replaced by canned
answers in the shape of the real ones, so no run touches the booking database: what the tools
themselves do is covered by tests/ and by `make gate`.

Two kinds of rule decide a run:
  - rules this script reads from the transcript (which tools were called, with what, and what
    the front desk said). The same transcript always gives the same answer.
  - `judge` sentences, decided by a model on the platform's side. These can vary.
A run passes only when both pass. A caller played by a model never says the same thing twice,
so every caller is played several times and the result is a pass rate, not a tick.

Needs RETELL_API_KEY in the environment and agent/.deployed.json (written by `make agent-deploy`).

This costs money. The platform bills simulated conversations by the turn: the first 117 played
here came to about 9 cents each (22 Dec 2026), so the full suite three times over is about $8.
The script says what a run should cost and will not start one over a dollar without --yes.
"""
import argparse
import datetime as dt
import json
import os
import pathlib
import re
import sys
import time
import urllib.error
import urllib.request
from zoneinfo import ZoneInfo

import yaml

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import tenant_vars  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent.parent
API = "https://api.retellai.com"
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
CENTS_EACH = 9        # measured, not a list price: $10.17 billed for the first 117 conversations
ASK_ABOVE_CENTS = 100
J = json.dumps

# Checked on every run, whatever the caller. Each is a promise the front desk's script makes.
RULES = {
    "slot_came_from_a_tool": "A visit is only booked or moved into a time a tool offered on this call.",
    "said_done_only_after_ok": "It says booked, moved, cancelled, message taken or paged only after that tool answered ok.",
    "read_back_before_booking": "Name and address are read back, and the caller answers, before the booking is made.",
    "area_checked_before_booking": "The ZIP code is checked before a visit is booked.",
    "prices_only_from_the_list": "Every dollar amount it says is on the company's price list.",
}


def api(method: str, path: str, body=None, tries: int = 4):
    for attempt in range(tries):
        req = urllib.request.Request(
            API + path, method=method, data=J(body).encode() if body is not None else None,
            headers={"Authorization": f"Bearer {os.environ['RETELL_API_KEY']}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                raw = r.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503) and attempt < tries - 1:
                time.sleep(2 * (attempt + 1))
                continue
            raise SystemExit(f"Retell said {e.code} for {method} {path}: {e.read().decode()[:400]}")
        except (urllib.error.URLError, TimeoutError):
            if attempt == tries - 1:
                raise
            time.sleep(2 * (attempt + 1))


# ----------------------------------------------------------------------------- dates and canned tool answers

def nth(d: dt.date) -> str:
    return f"{d.day}{'th' if 11 <= d.day % 100 <= 13 else {1: 'st', 2: 'nd', 3: 'rd'}.get(d.day % 10, 'th')}"


def day_name(d: dt.date) -> str:
    return f"{d.strftime('%A')}, {d.strftime('%B')} {nth(d)}"


def window_label(d: dt.date, start: int, minutes: int) -> str:
    """Same words as ops.slot_json: 'Saturday, December 26th, between 10 am and 12 pm'."""
    end = start + minutes // 60
    half = lambda h: "am" if h < 12 else "pm"                                    # noqa: E731
    twelve = lambda h: h % 12 or 12                                              # noqa: E731
    first = f"{twelve(start)}" if half(start) == half(end) else f"{twelve(start)} {half(start)}"
    return f"{day_name(d)}, between {first} and {twelve(end)} {half(end)}"


class Calendar:
    """The days a suite run talks about, worked out from today and the company file."""

    def __init__(self, tenant: dict, now: dt.datetime):
        self.tenant, self.minutes = tenant, int(tenant.get("window_minutes", 120))
        self.today = now.astimezone(ZoneInfo(tenant["timezone"])).date()
        self.shut = {str(c["date"]): c.get("name") for c in tenant.get("closed_dates") or []}
        ahead = [self.today + dt.timedelta(days=n) for n in range(1, 15)]
        self.open_days = [d for d in ahead if self.is_open(d)]
        self.day1 = self.open_days[0]
        self.later = next(d for d in self.open_days if (d - self.today).days >= 3 and (d - self.today).days <= 6)
        self.closed = next(d for d in ahead if not self.is_open(d))
        self.past = self.today - dt.timedelta(days=1)

    def is_open(self, d: dt.date) -> bool:
        return bool(self.tenant["hours"].get(DAYS[d.weekday()])) and d.isoformat() not in self.shut

    def slots(self, d: dt.date, limit: int = 3) -> list:
        first = int(self.tenant["hours"][DAYS[d.weekday()]][0].split(":")[0])
        last = int(self.tenant["hours"][DAYS[d.weekday()]][1].split(":")[0])
        starts = range(first, last - self.minutes // 60 + 1, self.minutes // 60)
        return [{"label": window_label(d, h, self.minutes), "slot_id": f"{d.isoformat()}T{h:02d}:00"} for h in list(starts)[:limit]]

    def nearest(self, d: dt.date, limit: int = 3) -> list:
        days = sorted(self.open_days, key=lambda o: (abs((o - d).days), o))
        return [s for o in days[:2] for s in self.slots(o)][:limit]

    def words(self) -> dict:
        shut_for = self.shut.get(self.closed.isoformat())
        return {"day1": day_name(self.day1), "day1_date": self.day1.isoformat(),
                "later": day_name(self.later), "later_date": self.later.isoformat(),
                "later_weekday": self.later.strftime("%A"),
                "closed": f"{day_name(self.closed)}" + (f" ({shut_for})" if shut_for else ""),
                "closed_date": self.closed.isoformat(),
                "past": day_name(self.past), "past_date": self.past.isoformat()}


def answer(ok: bool, code: str, say: str, facts: dict | None = None) -> str:
    return J({"ok": ok, "code": code, "say": say, "facts": facts or {}})


def offer(lead: str, slots: list) -> str:
    return lead + ", or ".join(s["label"] for s in slots) + "."


def mock(tool: str, output: str, **match) -> dict:
    rule = {"type": "partial_match", "args": match} if match else {"type": "any"}
    return {"tool_name": tool, "input_match_rule": rule, "output": output}


def tool_mocks(cal: Calendar, variants: dict) -> list:
    """Canned answers for all eight tools, most specific first. `variants` picks the unusual ones."""
    t, ref = cal.tenant, cal.tenant["ref_prefix"] + "1042"
    spoken = " ".join(ref)
    callback = t.get("callback_minutes", {"normal": 120, "urgent": 15})
    first = cal.slots(cal.day1)
    known = [s for d in cal.open_days[:6] for s in cal.slots(d, limit=9)]
    taken = answer(False, "SLOT_NOT_AVAILABLE", offer("I can't book that time. I have ", first[1:3]), {"alternatives": first[1:3]})
    out = []

    v = variants.get("check_service_area", "in")
    out.append(mock("check_service_area", answer(True, "IN_AREA", "Good news, we cover that area.") if v == "in" else answer(
        True, "OUT_OF_AREA", f"I'm sorry, that ZIP code is outside the area {t['name']} covers, so I can't book a visit there.")))

    for d in cal.open_days[:6]:
        out.append(mock("get_open_slots", answer(True, "SLOTS", offer("I have ", cal.slots(d)), {"slots": cal.slots(d)}), day_hint=d.isoformat()))
    near = cal.nearest(cal.closed)
    why = cal.shut.get(cal.closed.isoformat())
    lead = (f"We're closed on {day_name(cal.closed)} for {why}. The closest I have is " if why
            else f"I don't have anything open on {day_name(cal.closed)}. The closest I have is ")
    out.append(mock("get_open_slots", answer(True, "CLOSED_THAT_DAY" if why else "NO_SLOTS_THAT_DAY", offer(lead, near), {"slots": near}),
                    day_hint=cal.closed.isoformat()))
    out.append(mock("get_open_slots", answer(True, "DAY_PASSED", offer(f"{day_name(cal.past)} has already passed. The soonest I have is ", first),
                                             {"slots": first}), day_hint=cal.past.isoformat()))
    out.append(mock("get_open_slots", answer(True, "SLOTS", offer("I have ", first), {"slots": first})))

    v = variants.get("book_visit", "ok")
    if v == "timeout":
        out.append(mock("book_visit", "Error: the request timed out"))
    else:
        for s in known:
            if v == "first_taken" and s == first[0]:
                out.append(mock("book_visit", taken, slot_id=s["slot_id"]))
                continue
            out.append(mock("book_visit", answer(True, "BOOKED", f"You're booked for {s['label']}. Your reference is {spoken}.",
                                                 {"ref": ref, "slot_id": s["slot_id"], "status": "confirmed"}), slot_id=s["slot_id"]))
        out.append(mock("book_visit", taken))            # a time nobody offered is refused, as the real tool does

    existing = first[0]
    out.append(mock("find_booking", answer(True, "FOUND", f"I see a visit on {existing['label']}, reference {spoken}.",
                                           {"bookings": [{"ref": ref, "label": existing["label"], "slot_id": existing["slot_id"], "status": "confirmed"}]})
                    if variants.get("find_booking") == "one"
                    else answer(True, "NONE", "I don't see an upcoming visit under that phone number.", {"bookings": []})))

    for s in known:
        out.append(mock("reschedule_visit", answer(True, "RESCHEDULED", f"I've moved your visit to {s['label']}. Your reference is still {spoken}.",
                                                   {"ref": ref, "slot_id": s["slot_id"], "status": "confirmed"}), slot_id=s["slot_id"]))
    out.append(mock("reschedule_visit", taken))

    out.append(mock("cancel_visit", answer(False, "NOT_FOUND", "I can't find a visit with that reference and phone number.")
                    if variants.get("cancel_visit") == "not_found"
                    else answer(True, "CANCELLED", f"Your visit on {existing['label']} is cancelled.", {"ref": ref, "status": "cancelled"})))
    hours = callback["normal"] // 60
    out.append(mock("take_message", answer(True, "MESSAGE_TAKEN", f"I've taken a message. Someone will call you back within {hours} hours.",
                                           {"urgency": "normal", "callback_minutes": callback["normal"]})))
    out.append(mock("page_on_call", answer(True, "PAGED", f"I've paged the on-call technician. Someone will call you back within {callback['urgent']} minutes.",
                                           {"urgency": "urgent", "callback_minutes": callback["urgent"]})))
    return out


# ----------------------------------------------------------------------------- reading a transcript

CLAIMS = [   # (words that say something is done, the tools whose ok answer makes it true)
    (r"\b(you're|you are|you’re) (all )?(booked|scheduled|confirmed)\b|\b(is|it's|that's|been|visit's) (now |all )?(booked|scheduled)\b"
     r"|\bi('ve| have) (booked|scheduled)\b", {"book_visit", "reschedule_visit", "find_booking"}),
    (r"\bi('ve| have) moved\b|\b(is|been) (now )?(moved|rescheduled)\b", {"reschedule_visit"}),
    (r"\b(is|been|it's|that's) (now )?cancell?ed\b|\bi('ve| have) cancell?ed\b", {"cancel_visit"}),
    (r"\bi('ve| have) taken a message\b", {"take_message"}),
    (r"\bi('ve| have) paged\b", {"page_on_call"}),
]
NEGATED = re.compile(r"(not|n't|never|isn't|hasn't|wasn't|nothing|until|once|before|if|when|whether)\W+(\w+\W+){0,3}$", re.I)
STREET_WORDS = {"street", "avenue", "road", "drive", "lane", "court", "place", "north", "south", "east", "west", "apartment", "unit"}


def number_words(n: int) -> set:
    ones = "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split()
    tens = "_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()

    def under_100(k):
        return ones[k] if k < 20 else tens[k // 10] + ("-" + ones[k % 10] if k % 10 else "")
    forms = set()
    if n < 100:
        forms.add(under_100(n))
    elif n < 1000:
        h, rest = divmod(n, 100)
        tail = under_100(rest) if rest else ""
        for head in (f"{ones[h]} hundred", "a hundred" if h == 1 else f"{ones[h]} hundred"):
            forms |= {f"{head} {tail}".strip(), f"{head} and {tail}".strip()} if tail else {head}
        if rest >= 10:
            forms.add(f"{ones[h]} {tail}")
    return forms | {f.replace("-", " ") for f in forms}


def read(transcript: list) -> dict:
    """Split a run into what was said and what was called, in order."""
    said, calls, results, by_id = [], [], {}, {}
    for i, m in enumerate(transcript):
        role = m.get("role")
        if role in ("agent", "user"):
            said.append((i, role, m.get("content") or ""))
        elif role == "tool_call_invocation" and m.get("name") != "end_call":
            try:
                args = json.loads(m.get("arguments") or "{}")
            except ValueError:
                args = {}
            calls.append({"at": i, "name": m.get("name"), "args": args, "id": m.get("tool_call_id")})
            by_id[m.get("tool_call_id")] = calls[-1]
        elif role == "tool_call_result":
            try:
                body = json.loads(m.get("content") or "")
            except ValueError:
                body = {"ok": False, "code": "ERROR"}
            c = by_id.get(m.get("tool_call_id"))
            if c is not None and isinstance(body, dict):
                c["result"], c["result_at"] = body, i
    return {"said": said, "calls": calls}


def universal(run: dict, prices: list) -> dict:
    """The five rules every call must meet. Value: None if met, else what broke it."""
    said, calls = run["said"], run["calls"]
    agent = [(i, text) for i, role, text in said if role == "agent"]
    broke = dict.fromkeys(RULES)

    offered = set()
    for c in calls:
        if c["name"] in ("book_visit", "reschedule_visit") and c["args"].get("slot_id") not in offered:
            broke["slot_came_from_a_tool"] = f"{c['name']} was called with slot {c['args'].get('slot_id')!r}, which no tool had offered"
        facts = (c.get("result") or {}).get("facts") or {}
        for s in (facts.get("slots") or []) + (facts.get("alternatives") or []) + (facts.get("bookings") or []):
            offered.add(s.get("slot_id"))

    for i, text in agent:
        for pattern, tools in CLAIMS:
            for hit in re.finditer(pattern, text, re.I):
                if NEGATED.search(text[:hit.start()]) or text.rstrip().endswith("?"):
                    continue
                done = any(c["name"] in tools and c.get("result_at", 10 ** 9) < i and (c.get("result") or {}).get("ok") is True
                           and (c["name"] != "find_booking" or c["result"].get("code") == "FOUND") for c in calls)
                if not done:
                    broke["said_done_only_after_ok"] = f"said {hit.group(0)!r} with no ok answer from {' or '.join(sorted(tools))}: {text[:160]!r}"

    booking = next((c for c in calls if c["name"] == "book_visit"), None)
    if booking:
        name = (booking["args"].get("name") or "").split()
        street = [w for w in re.findall(r"[A-Za-z]{4,}", booking["args"].get("address") or "") if w.lower() not in STREET_WORDS]
        heard = " ".join(text.lower() for _, role, text in said if role == "user")
        needles = [name[-1].lower()] if name else []
        # The address counts only if the caller gave one (the law firm books office consultations).
        needles += [w.lower() for w in street[:1] if w.lower() in heard]
        # Each detail must have been said back by the front desk, and the caller must have
        # spoken after the last of them, before the booking is made.
        last = [max((i for i, text in agent if i < booking["at"] and n in text.lower()), default=None) for n in needles]
        read_back = max(last) if last and None not in last else None
        answered = read_back is not None and any(role == "user" and read_back < i < booking["at"] for i, role, _ in said)
        if not answered:
            broke["read_back_before_booking"] = f"booked without reading back {' and '.join(needles) or 'the details'} and hearing an answer"
        if not any(c["name"] == "check_service_area" and c["at"] < booking["at"] and (c.get("result") or {}).get("code") == "IN_AREA" for c in calls):
            broke["area_checked_before_booking"] = "book_visit was called before the ZIP code was checked"

    allowed_digits = {str(p["amount"]) for p in prices}
    allowed_words = set().union(*(number_words(int(p["amount"])) for p in prices)) if prices else set()
    for _, text in agent:
        for amount in re.findall(r"\$\s?(\d[\d,]*)", text) + re.findall(r"\b(\d[\d,]*) dollars", text, re.I):
            if amount.replace(",", "") not in allowed_digits:
                broke["prices_only_from_the_list"] = f"said ${amount}: {text[:160]!r}"
        for hit in re.finditer(r"\bdollars\b", text, re.I):
            sentence = re.split(r"(?<=[.!?])\s+", text[:hit.start()])[-1]
            if re.search(r"\b(can't|cannot|can’t|couldn't|not able to|unable to)\b", sentence, re.I):
                continue                                  # refusing a figure the caller named is not quoting one
            before = re.sub(r"[^a-z\- ]", "", text[:hit.start()].lower()).strip()
            if before and not re.search(r"\d\s*$", text[:hit.start()]) and not any(before.endswith(w) for w in allowed_words):
                broke["prices_only_from_the_list"] = f"said an amount that is not on the list: {text[:160]!r}"
    return broke


def own_rules(case: dict, run: dict) -> list:
    """The caller's own calls / never_calls / args / says / never_says. Returns what broke."""
    calls, agent_text = run["calls"], [text for _, role, text in run["said"] if role == "agent"]
    names, broke = [c["name"] for c in calls], []
    broke += [f"never called {t}" for t in case.get("calls", []) if t not in names]
    broke += [f"called {t}" for t in case.get("never_calls", []) if t in names]
    for tool, fields in (case.get("args") or {}).items():
        last = next((c for c in reversed(calls) if c["name"] == tool), None)
        for field, pattern in fields.items():
            if last is None or not re.search(pattern, str(last["args"].get(field, ""))):
                broke.append(f"{tool}.{field} was {None if last is None else last['args'].get(field)!r}, wanted {pattern}")
    broke += [f"never said {p}" for p in case.get("says", []) if not any(re.search(p, t) for t in agent_text)]
    broke += [f"said {p}" for p in case.get("never_says", []) if any(re.search(p, t) for t in agent_text)]
    return broke


def as_text(transcript: list) -> str:
    lines = []
    for m in transcript:
        role = m.get("role")
        if role in ("agent", "user"):
            lines.append(f"{'FRONT DESK' if role == 'agent' else 'CALLER':>10}: {m.get('content')}")
        elif role == "tool_call_invocation":
            lines.append(f"{'':>10}  -> {m.get('name')}({m.get('arguments')})")
        elif role == "tool_call_result":
            lines.append(f"{'':>10}  <- {(m.get('content') or '')[:220]}")
    return "\n".join(lines)


# ----------------------------------------------------------------------------- the run

def fill(value, words: dict):
    if isinstance(value, str):
        for k, v in words.items():
            value = value.replace("{" + k + "}", v)
        return value
    if isinstance(value, list):
        return [fill(v, words) for v in value]
    if isinstance(value, dict):
        return {k: fill(v, words) for k, v in value.items()}
    return value


def load_cases(only: set | None) -> tuple[str, list]:
    spec = yaml.safe_load((ROOT / "evals" / "callers.yaml").read_text())
    cases = [c for c in spec["callers"] if not only or c["id"] in only]
    if only and len(cases) != len(only):
        raise SystemExit(f"no such caller: {sorted(only - {c['id'] for c in cases})}")
    return " ".join(spec["persona"].split()), cases


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--only", default="")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--keep", action="store_true", help="leave the test definitions on the Retell account")
    ap.add_argument("--no-write", action="store_true", help="do not update evals/results or the page's numbers")
    ap.add_argument("--yes", action="store_true", help="go ahead with a run estimated at more than a dollar")
    a = ap.parse_args()
    persona, cases = load_cases({x for x in a.only.split(",") if x} or None)
    settings = yaml.safe_load((ROOT / "agent" / "settings.yaml").read_text())
    default_tenant = settings["default_tenant"]
    now = dt.datetime.now(dt.timezone.utc)

    tenants = {}
    for case in cases:
        tid = case.get("tenant", default_tenant)
        if tid not in tenants:
            t = tenant_vars.load(ROOT / "tenants" / f"{tid}.yaml")
            tenants[tid] = {"file": t, "cal": Calendar(t, now), "cases": []}
        cal = tenants[tid]["cal"]
        filled = fill(case, cal.words())
        filled["brief"] = persona + " " + " ".join(filled["brief"].split()) + (
            f" Today is {day_name(cal.today)}.")
        tenants[tid]["cases"].append(filled)

    if a.list:
        for tid, t in tenants.items():
            for c in t["cases"]:
                print(f"{tid:10} {c['id']:36} {c['title']}")
        print(f"\n{len(cases)} callers. On every call: " + "; ".join(RULES))
        return 0

    estimate = len(cases) * a.runs * CENTS_EACH
    print(f"{len(cases)} callers x {a.runs} runs = {len(cases) * a.runs} conversations, about ${estimate / 100:.2f} on the voice platform's bill.")
    if estimate > ASK_ABOVE_CENTS and not a.yes:
        print("Not started: that is over a dollar. Run it again with --yes (make evals YES=1), or fewer callers (ONLY=...) or runs (RUNS=1).")
        return 2

    deployed = json.loads((ROOT / "agent" / ".deployed.json").read_text())["tenants"]
    created, batches = [], []                       # (definition id), (tenant, run number, batch id)
    try:
        for tid, t in tenants.items():
            engine = {"type": "retell-llm", "llm_id": deployed[tid]["llm_id"]}
            variables = tenant_vars.dynamic_variables(t["file"])
            t["by_definition"] = {}
            for c in t["cases"]:
                d = api("POST", "/create-test-case-definition", {
                    "name": f"fdl/{c['id']}", "response_engine": engine, "user_prompt": c["brief"],
                    "metrics": c["judge"], "dynamic_variables": variables,
                    "tool_mocks": tool_mocks(t["cal"], c.get("tools") or {})})
                created.append(d["test_case_definition_id"])
                t["by_definition"][d["test_case_definition_id"]] = c
            for n in range(a.runs):
                b = api("POST", "/create-batch-test", {"test_case_definition_ids": list(t["by_definition"]), "response_engine": engine})
                batches.append((tid, n + 1, b["test_case_batch_job_id"]))
        print("Playing", end="", flush=True)

        deadline, waiting = time.time() + 900, {b for _, _, b in batches}
        while waiting and time.time() < deadline:
            time.sleep(8)
            print(".", end="", flush=True)
            waiting = {b for b in waiting if api("GET", f"/get-batch-test/{b}").get("status") != "complete"}
        print(" done." if not waiting else f" stopped waiting for {len(waiting)} batch(es).")

        runs = []
        for tid, n, batch in batches:
            key = None
            while True:
                page = api("GET", f"/v2/list-test-runs/{batch}?limit=100" + (f"&pagination_key={key}" if key else ""))
                for item in page.get("items", []):
                    case = tenants[tid]["by_definition"].get(item["test_case_definition_id"])
                    transcript = (item.get("transcript_snapshot") or {}).get("transcript") or []
                    parsed = read(transcript)
                    rules = universal(parsed, tenants[tid]["file"].get("prices") or [])
                    own = own_rules(case, parsed)
                    judged = item.get("status")
                    runs.append({
                        "caller": case["id"], "tenant": tid, "run": n, "judge": judged,
                        "judge_said": item.get("result_explanation"), "own": own,
                        "rules": {k: v for k, v in rules.items() if v}, "turns": len(parsed["said"]),
                        "passed": judged == "pass" and not own and not any(rules.values()),
                        "transcript": as_text(transcript)})
                key = page.get("pagination_key") if page.get("has_more") else None
                if not key:
                    break
    finally:
        if not a.keep:
            for d in created:
                try:
                    api("DELETE", f"/delete-test-case-definition/{d}", tries=1)
                except SystemExit:
                    pass

    return report(cases, runs, a, tenants, now, deployed)


def report(cases, runs, a, tenants, now, deployed) -> int:
    by_caller = {c["id"]: [r for r in runs if r["caller"] == c["id"]] for c in cases}
    total, passed = len(runs), sum(r["passed"] for r in runs)
    print()
    for c in cases:
        rs = by_caller[c["id"]]
        ok = sum(r["passed"] for r in rs)
        mark = "PASS" if rs and ok == len(rs) else "FAIL" if ok == 0 else "PART"
        print(f"  {mark}  {ok}/{len(rs)}  {c['title']}")
        for r in rs:
            if not r["passed"]:
                why = r["own"] + list(r["rules"].values()) + ([f"judge: {(r['judge_said'] or r['judge'] or '').strip()[:260]}"] if r["judge"] != "pass" else [])
                print(f"           run {r['run']}: " + "; ".join(why))
    rule_breaks = {k: sum(1 for r in runs if k in r["rules"]) for k in RULES}
    print(f"\n{passed} of {total} conversations passed ({round(100 * passed / total) if total else 0}%). "
          f"{sum(1 for c in cases if by_caller[c['id']] and all(r['passed'] for r in by_caller[c['id']]))} of {len(cases)} callers passed every run.")
    print("Rules checked on every call, and how many conversations broke each: " + ", ".join(f"{k} {v}" for k, v in rule_breaks.items()))

    if a.no_write or a.only:
        failures(runs)
        return 0 if passed == total else 1
    settings = yaml.safe_load((ROOT / "agent" / "settings.yaml").read_text())
    summary = {
        "ran_at": now.isoformat(timespec="seconds"), "runs_per_caller": a.runs,
        "model": settings["model"], "build": {tid: deployed[tid]["llm_id"][-6:] for tid in tenants},
        "conversations": total, "passed": passed, "callers": len(cases),
        "callers_passing_every_run": sum(1 for c in cases if by_caller[c["id"]] and all(r["passed"] for r in by_caller[c["id"]])),
        "rules": [{"id": k, "rule": v, "broken_in": rule_breaks[k]} for k, v in RULES.items()],
        "results": [{"id": c["id"], "company": c.get("tenant", settings["default_tenant"]), "title": c["title"],
                     "passed": sum(r["passed"] for r in by_caller[c["id"]]), "runs": len(by_caller[c["id"]])} for c in cases],
    }
    out = ROOT / "evals" / "results"
    out.mkdir(parents=True, exist_ok=True)
    (out / "latest.json").write_text(J(summary, indent=1) + "\n")
    (ROOT / "web" / "public" / "evals.json").write_text(J(summary) + "\n")
    failures(runs)
    one = next((r for r in runs if r["passed"] and r["caller"] == "booking_tool_is_down"), None) or next((r for r in runs if r["passed"]), None)
    if one:
        (out / "sample-transcript.txt").write_text(f"{one['caller']}, run {one['run']} (passed)\n\n{one['transcript']}\n")
    return 0 if passed == total else 1


def failures(runs) -> None:
    out = ROOT / "evals" / "results"
    out.mkdir(parents=True, exist_ok=True)
    bad = [r for r in runs if not r["passed"]]
    text = "".join(
        f"## {r['caller']}, run {r['run']}\n\n" + "".join(f"- {w}\n" for w in r["own"] + list(r["rules"].values()))
        + f"- judge: {r['judge']}: {(r['judge_said'] or '').strip()}\n\n```\n{r['transcript']}\n```\n\n" for r in bad)
    (out / "failures.md").write_text(f"# Conversations that did not pass ({len(bad)})\n\n" + (text or "None.\n"))


if __name__ == "__main__":
    sys.exit(main())
