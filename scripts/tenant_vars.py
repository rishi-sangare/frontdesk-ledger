"""Turn a tenant YAML file into the dynamic variables the agent prompt uses.

The same function feeds the agent's fallback variables (deploy time) and the inbound gate
(per call), so the prompt and the tenant file cannot drift apart.
"""
import datetime
import pathlib

import yaml

DAY_NAMES = [("mon", "Monday"), ("tue", "Tuesday"), ("wed", "Wednesday"), ("thu", "Thursday"),
             ("fri", "Friday"), ("sat", "Saturday"), ("sun", "Sunday")]


def _clock(hhmm: str) -> str:
    h, m = (int(x) for x in hhmm.split(":"))
    suffix = "am" if h < 12 else "pm"
    h12 = h % 12 or 12
    return f"{h12}:{m:02d} {suffix}" if m else f"{h12} {suffix}"


def hours_summary(hours: dict) -> str:
    """{'mon': ['08:00','18:00'], ...} -> 'Monday to Friday 8 am to 6 pm, Saturday 8 am to 2 pm, closed Sunday'"""
    runs = []
    for key, name in DAY_NAMES:
        span = tuple(hours[key]) if hours.get(key) else None
        if runs and runs[-1][0] == span:
            runs[-1][2] = name
        else:
            runs.append([span, name, name])
    parts = []
    for span, first, last in runs:
        days = first if first == last else f"{first} to {last}"
        parts.append(f"closed {days}" if span is None else f"{days} {_clock(span[0])} to {_clock(span[1])}")
    return ", ".join(parts)


def closed_summary(closed: list | None) -> str:
    """[{'date': '2026-12-25', 'name': 'Christmas Day'}] -> ', closed December 25th (Christmas Day)'"""
    parts = []
    for c in closed or []:
        d = datetime.date.fromisoformat(str(c["date"]))
        nth = "th" if 11 <= d.day % 100 <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(d.day % 10, "th")
        parts.append(f"{d.strftime('%B')} {d.day}{nth}" + (f" ({c['name']})" if c.get("name") else ""))
    return (", closed " + " and ".join(parts)) if parts else ""


def price_list(prices: list) -> str:
    out = []
    for p in prices:
        line = f"{p['item']} ${p['amount']}"
        if p.get("note"):
            line += f" ({p['note']})"
        out.append(line)
    return "; ".join(out)


def load(path) -> dict:
    return yaml.safe_load(pathlib.Path(path).read_text())


def dynamic_variables(tenant: dict) -> dict:
    """Every value must be a string: Retell rejects anything else."""
    front_desk = ((tenant.get("agent") or {}).get("front_desk_name") or "").strip()
    return {
        "tenant_id": tenant["id"],
        "company_name": tenant["name"],
        "demo_notice": " ".join(tenant["demo_notice"].split()),
        "system_timezone": tenant["timezone"],
        "services": ", ".join(tenant["services"]),
        "hours_summary": hours_summary(tenant["hours"]) + closed_summary(tenant.get("closed_dates")),
        "service_area_summary": tenant["service_area_summary"],
        "price_list": price_list(tenant["prices"]),
        # The sentence the agent must say word for word in an emergency. Each company's script
        # uses the one that fits it.
        "gas_smell_line": " ".join(tenant["emergencies"].get("gas_smell", "Not used by this company.").split()),
        "emergency_line": " ".join(next(iter(tenant["emergencies"].values())).split()),
        # Replaced per call when the front desk is calling a website lead back.
        "front_desk_name": front_desk or "the front desk",
        "greeting": f"Thanks for calling {tenant['name']}" + (f", this is {front_desk}." if front_desk else "."),
        "lead_note": "This is an ordinary inbound call. The caller rang you.",
    }
