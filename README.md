# Front Desk Ledger

**An AI receptionist that has to prove what it told the caller.**

It answers the phone, books visits, takes messages and sets call-backs. After every call, a
separate checker compares what the caller was told with what is actually in the database.
Anything that does not match is repaired, or handed to a person, and the page shows the
evidence.

![MIT licence](https://img.shields.io/badge/licence-MIT-2f6b55)
![Tests](https://img.shields.io/badge/tests-139%20unit%20%2B%2018%20live-2f6b55)
![Release gate](https://img.shields.io/badge/release%20gate-9%2F9-2f6b55)
![Cost](https://img.shields.io/badge/browser%20call-8.3%C2%A2%20a%20minute-555)

![A call where the booking was lost on purpose, caught by the checker and repaired 16 seconds after the call ended](docs/img/live.png)

> **A working demo, not a product.** Brasswick Plumbing & Heating and Wrenlow Legal are
> made-up companies. There are no clients and no production traffic. Every real call so far
> was a test call made by me.

## Try it

| | |
|---|---|
| **In a browser** | https://frontdesk-ledger.tail1a319f.ts.net, press **Call from this browser** |
| **By phone** | +1 (614) 827-6565 (US number, Brasswick) |
| **Something to say** | "I have a leak under my kitchen sink, ZIP 43215. Can someone come out?" |
| **Break it on purpose** | Pick a fault before calling, then watch the **Live call** screen |

It runs on my own computer. If it does not answer, the computer is off.

## The idea in three lines

1. **The agent only talks.** It cannot write a booking. It can only ask through one of nine
   tools, and it may only say "you're booked" by reading a sentence the database wrote after
   the booking was stored and read back.
2. **The database decides.** Hours, closed days, service area and "no two visits for one crew
   at once" are rules in Postgres. Nothing said on the call can change them.
3. **A checker proves it afterwards.** A separate service, with read-only access, lists every
   promise made on the call and looks for each one. Broken promises are repaired within
   seconds.

## The screens

| | |
|---|---|
| ![Call screen](docs/img/call.png) | ![How it runs](docs/img/how.png) |
| **Call**: the number, the browser call button, what the company covers and the ZIP codes it serves | **How it runs**: the five parts and live figures from each |
| ![Schedule](docs/img/schedule.png) | ![Safeguards](docs/img/safeguards.png) |
| **Schedule**: every booked visit, mirrored to a public Google Calendar | **Safeguards**: what goes wrong on real phone lines, and what happens here |

## How a call flows

```mermaid
flowchart LR
    caller([Caller<br/>phone or browser]) -- speech --> retell[Retell<br/>voice + gpt-4.1-mini]
    retell -- signed request --> n8n[n8n<br/>check signature]
    n8n -- one function call --> pg[(Postgres<br/>rules and bookings)]
    pg -- "{ ok, code, say, facts }" --> retell
    pg -. copy, with retries .-> google[Google Calendar<br/>and Sheet]

    retell -. after the call .-> events[Call events<br/>and summary]
    events --> checker[Checker<br/>said vs found]
    checker -- anything untrue --> repair[Repair<br/>every 10 s]
    repair -- if it cannot --> person([A person<br/>gets a task])
```

Every tool ends in one SQL function and answers in the same shape:

```json
{
  "ok": true,
  "code": "BOOKED",
  "say": "You're booked for Tuesday, December 22nd, between 2 and 4 pm. Your reference is B W 1 0 4 2.",
  "facts": { "ref": "BW1042", "slot_id": "2026-12-22T14:00", "crew": "crew-a" }
}
```

`say` is built from the row that was stored and read back, never from the request. If a
tool fails, times out or returns nothing, the agent says it could not confirm and leaves a
message for a person. It never says "booked".

## Said versus did

After a call ends, Retell sends its events. The checker then lists what was promised, from
two sources: the tool answers the agent read out, and the fields Retell extracts from the
conversation. The second catches an agent that says "you're booked" when no tool confirmed it.

| Verdict | Meaning |
|---|---|
| **kept** | What was said exists |
| **broken** | It was said, and it does not exist |
| **mismatch** | It exists, but differs from what was said |
| **unreported action** | It exists, and the caller was told it had failed |
| **repaired** | It was broken or different, the repair fixed it, and the checker saw the fix itself |
| **unverifiable** | There is nothing to look at to decide |

### Break it on purpose

Any visitor can arm one fault before calling. It travels in the call's signed metadata, so it
affects that call only. The checker is not told: it finds the problem the same way it would
find a real one.

| Fault | What happens | What follows |
|---|---|---|
| Lose my booking | The agent confirms, then the booking disappears | broken, then booked again |
| Wrong time | One time is said, a later one is stored | mismatch, then moved back |
| Lost reply | The booking is stored, the answer never reaches the agent | unreported action, a task for a person |
| Tool down | The booking tool fails | nothing is promised, a message is taken |
| Slow tool | Booking takes four seconds | kept |

`make sim FAULT=lost_booking` plays any of these without a voice call.

## What else it handles

| | |
|---|---|
| **Call-backs** | "I'm busy, call me back at four." The agent asks when, saves it, and reads it back. No time given, or the caller hangs up first: it is set for 30 minutes later. The demo dials no one. |
| **Two callers, one slot** | Twenty callers race for the same window with two crews: exactly two get it, eighteen are offered other times in the same answer. |
| **Retries** | The same booking request sent ten times at once books once. |
| **Who can change a visit** | Only the phone number a visit was booked under can move or cancel it. Numbers are stored as a hash plus the last two digits. |
| **Follow-ups** | A real prospect who hangs up without booking gets up to three nudges, stopped the moment they book or are called back. Held, never sent, in this demo. |
| **Reminders** | A day and two hours before a visit, and a 7 am digest for the owner. Held, never sent, in this demo. |
| **Google copy** | Each booking is copied to a calendar and a sheet, off the call path, with retries. If Google is down, calls still work. |
| **Drift** | Every 5 minutes the calendar is compared with the bookings. A visit someone moved by hand becomes an incident. |
| **Limits** | Calls per caller per day, calls per company per day, a daily budget and a cap on call length. Over a limit, the call is turned away before it costs anything. |
| **Two companies** | A plumber and a law firm's intake desk run on the same workflows. A new company is one YAML file. |

## What a minute costs

Read from Retell's own bill for the demo's test calls. Details in [docs/COSTS.md](docs/COSTS.md).

| Part | Cents a minute |
|---|---|
| Voice platform (Retell) | 5.5 |
| Voice | 1.5 |
| Language model (gpt-4.1-mini) | 1.3 |
| **Browser call** | **8.3** |
| Phone line (Telnyx, through Retell) | + 3.0 |
| **Phone call** | **11.3** |

Eight real browser calls so far: about 1 minute 45 seconds and 14.6 cents each on average,
with a median reply time of about one second. A full booking call comes to 17 to 22 cents.
The page shows this split for every call. Eight calls are not a benchmark.

## The workflows

Eleven n8n workflows. The one on the call path does as little as possible: check the
signature, run one database function, answer. Everything else runs afterwards from queues in
Postgres.

| | Workflow | What it does |
|---|---|---|
| W0 | verify-retell | Refuses any request not signed by Retell, or older than five minutes |
| W2 | tools | The agent's nine tools. One database function each |
| W3 | mirror-outbox | Copies bookings to Google, reads them back, retries with backoff |
| W4 | post-call | Stores each call event once; records length, cost and reply speed |
| W5 | repair | Every 10 seconds, puts right what the checker found |
| W6 | follow-ups | Nudges after a call that ended without a booking |
| W7 | reminders-digest | Visit reminders and the owner's daily digest |
| W8 | lead-callback | A "call me back" web form. Built and tested; not shown on the page |
| W9 | drift-watch | Compares the calendar with the bookings |
| W10 | global-error | Catches any workflow failure |
| W11 | notify | Owner messages. Queue built and tested; delivery (Telegram) not connected, switched off |

Each one is described in [n8n/README.md](n8n/README.md).

## What the tests show

- `make test`: **139 tests** against a real Postgres. Booking races, retries, closed days,
  call-backs, the checker's verdicts, the repairs, and that the checker's database role cannot
  change anything it checks.
- `make test-live`: **18 tests** against the running workflows over HTTP. Unsigned, altered,
  replayed and wrongly signed requests are refused with a 401 and never reach a tool.
- `make gate`: plays a clean call, all five faults, a call to the second company and four
  requests that must be refused. **9 of 9** must end as expected before the agent is deployed.

Removing the no-overlap constraint makes the twenty-caller race book all twenty. That was
checked by hand.

## Run it

Needs Docker and [uv](https://docs.astral.sh/uv/).

```bash
make test-db    # a throwaway Postgres for the tests
make test
```

The full stack:

```bash
cp .env.example .env      # fill in the values at the top (openssl rand -hex 24)
make up
make migrate
make tenant
make workflows            # load the n8n workflows and switch them on
make sim                  # play a scripted call, no voice and no cost
```

Then open http://localhost:8080. To reach it from outside for free, `make funnel` gives a
fixed Tailscale address and `make tunnel` a throwaway Cloudflare one. A server setup is in
[docs/DEPLOY.md](docs/DEPLOY.md), phone numbers in [docs/PHONE.md](docs/PHONE.md), the Google
copy in [docs/MIRROR.md](docs/MIRROR.md), and a live-demo checklist in
[docs/DEMO-DAY.md](docs/DEMO-DAY.md).

Only the page, `/api/*` and `/webhook/*` are public. The n8n editor listens on localhost only.

## Layout

```
agent/           the prompt, tools, post-call fields and voice settings, deployed with make agent-deploy
db/migrations/   the schema, every rule and booking function, the checker's tables, roles
docs/            costs, phone, deploy, Google copy, demo checklist, queries for the latest call
ledger/          the checker (FastAPI, read-only) and the gate that starts browser calls
mirror/          the Google Apps Script that receives the calendar and sheet copies
n8n/workflows/   W0 to W11
scripts/         migrate, load a company, load workflows, deploy the agent, simulator, gate
tenants/         one YAML file per demo company
tests/           unit tests; tests/live runs against the real workflows
web/             the page
```

## Prior work

Checking what a voice agent said against what it did is not a new idea:
[Overhear](https://github.com/DevanshuNEU/overhear),
[Subpoena](https://github.com/aneesh2411/subpoena),
[voice-agent-ops](https://github.com/harsha-moparthy/voice-agent-ops), and
[Saybooked](https://saybooked.com), which sells read-back before confirming as an API. What
this project adds is the whole operated system in the open: the booking path, the check, the
repair and the evidence together.

## Honest limits

- Made-up companies and test calls only. No production traffic.
- The phone number has been reached over SIP, not yet from a handset on a real carrier.
- Call-backs are saved and shown; this demo does not dial out.
- Customer messages and owner messages are written but never sent.
- One computer, no high availability.
- How human the voice sounds is tuned by ear, on a handful of calls.

## Licence

MIT. See [LICENSE](LICENSE).
