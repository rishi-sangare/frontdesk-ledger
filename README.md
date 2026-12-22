# Front Desk Ledger

An open AI front desk for a plumbing company that does not exist, built so that it has to
prove what it did.

**Live demo you can call from a browser: https://frontdesk-ledger.tail1a319f.ts.net**
It runs on my own computer, so if it does not answer, the computer is off.

The voice agent (Retell) can only tell a caller "you're booked" by reading a sentence that
came back from a booking that was written and read back. A separate checker then compares
what callers were told with what actually exists, a repair workflow fixes what slipped
through, and a public page shows the evidence.

**Status: a working demo, not a product.** Brasswick Plumbing & Heating and Wrenlow Legal are
made-up companies. There are no clients and no production traffic here.

## What works today

| Piece | State |
|---|---|
| Booking database (Postgres) with a no-double-booking constraint | Done, tested |
| Booking protocol: 8 tools, each returns `{ok, code, say, facts}` | Done, tested |
| Idempotent retries (the same request twice books once) | Done, tested |
| Two database roles so the checker cannot change what it checks | Done, tested |
| Agent prompt, tools and post-call fields as files in `agent/`, deployed with `make agent-deploy` | Done, used on real calls |
| Docker Compose: Caddy, Postgres, n8n, checker service | Runs locally |
| n8n: signature check (W0) and the tools workflow (W2) | Done, tested over HTTP |
| Call simulator that signs requests the way Retell does | Done |
| Browser call button, with per-visitor and per-day limits | Done, four real calls made so far |
| Free public address from your own computer: fixed (`make funnel`) or throwaway (`make tunnel`) | Done, gate passes through both |
| n8n: call events (W4), stored once, call cost and speed recorded | Done, tested over HTTP |
| Checker (said vs did) as a separate read-only service | Done, tested |
| n8n: repair workflow (W5) and error workflow (W10) | Done, tested end to end |
| Five faults a visitor can arm on their own call | Done, tested end to end |
| Public page: six screens (Call, Live call, Schedule, Calls, How it runs, Safeguards) | Done |
| Latest call panel: each tool as it happens, then the check, then the cost split per minute | Done |
| Gate for calls that arrive by phone (`/api/v1/inbound-call`): signed, same limits, caller's number not stored | Done. A US number bought from Retell is attached; tested with a SIP call to that number, not yet from a handset |
| Mirror to a calendar and a sheet (W3), off the call path, with retries | Done, tested against the built-in stand-in. The Google script has not been run yet |
| Drift watch (W9): calendar compared with bookings every 5 minutes | Done, tested against the stand-in |
| Owner messages (W11): call summaries, "needs a person", daily digest | Queue done and tested. Telegram delivery not tried: no bot connected yet |
| Follow-up sequence with waits and stop conditions (W6) | Done, run live with short waits. Messages are held, never sent |
| Reminders and daily digest (W7) | Done, tested |
| "Call me back" form that rings the browser (W8) | Done. One real call: rang 3.3 seconds after the form |
| Second company: a law-firm intake desk on the same workflows | Done. One real call, booked and checked |
| Release gate (`make gate`): every scripted call and fault must end as expected | Done, 9 of 9 |

So far there have been four real voice calls, all made by me: a clean booking, one with the
"lose my booking" fault armed (marked broken, then repaired 15 seconds after the call ended),
one call-back, and one to the law firm. They ran about two minutes and about 17 cents each,
with a median time to answer of about 1 second as measured by Retell. Everything else on the
ledger is scripted test traffic, and the page labels it that way. Four calls are not a
benchmark.

## Said versus did

After a call ends, Retell sends its events to n8n (W4). They are verified, stored once, and
the call row is filled in. A few seconds later the checker, a separate FastAPI service whose
database role can only read the front desk's tables, lists what was promised on the call and
looks for each thing:

| Verdict | Meaning |
|---|---|
| kept | What was said exists |
| broken | It was said, and it does not exist |
| mismatch | It exists, but differs from what was said |
| unreported action | It exists, and the caller was told it had failed |
| repaired | It was broken or different, the repair workflow fixed it, and the checker saw the fix |
| unverifiable | There is nothing to look at to decide |

Promises come from two places: the answers the tools gave the agent, and the fields Retell
extracts from the conversation afterwards. The second catches an agent that says "you're
booked" when no tool confirmed it.

The repair workflow (W5) picks up broken, mismatch and unreported verdicts every ten seconds.
It books again if the time is still free, moves a booking back to the time that was said, or
opens a task for a person when it cannot fix it. A repair is only counted after the checker
has looked at the tables again itself.

### Breaking it on purpose

A visitor can arm one fault before calling. The fault travels in the call's signed metadata,
so it applies to that call only.

| Fault | What happens | What should follow |
|---|---|---|
| `lost_booking` | The agent confirms, then the booking disappears | broken, then booked again |
| `wrong_time` | The agent says one time, a later one is stored | mismatch, then moved back |
| `lost_reply` | The booking is stored, the answer never reaches the agent | unreported action, task for a person |
| `tool_down` | The booking tool fails | nothing is promised, a message is taken |
| `slow_tool` | Booking takes four seconds | kept |

`make sim FAULT=lost_booking` plays any of these without a voice call and prints the verdict.

`make gate` plays a clean call and all five faults, a faulty call to the second company, the
call-back form, and four requests that must be refused. It fails if any verdict or repair is
not the expected one. Run it before `make agent-deploy`.

## Off the call path

A caller is waiting while a tool runs, so the tools workflow does one thing: run a database
function and answer. Everything else happens afterwards, from queues in Postgres:

| Workflow | What it does | If it fails |
|---|---|---|
| W3 mirror-outbox | Copies each booking to a calendar and a sheet, records what was read back | Retries with backoff, dead after five tries, incident opened. Bookings unaffected |
| W9 drift-watch | Asks the calendar what it holds. A visit a person moved or deleted becomes an incident and an urgent task. An event added by hand blocks that time | A failed run is logged. An empty answer is never treated as an empty calendar |
| W11 notify | Sends the owner a summary of each checked call, anything that needs a person, and the digest | Three tries, then marked failed. Waits quietly until a chat is connected |
| W6 follow-ups | Three nudges after a call that ended without a booking, with a Wait before each | Stop conditions are checked at send time: booked, already called back, opted out |
| W7 reminders-digest | Reminders a day and two hours before a visit, and a 7 am digest for the owner | Rebuilt from the tables each run, so a missed run sends on the next |
| W8 lead-callback | A website form that rings the visitor's browser back, opening with why | The reason must be one of the listed services, so nothing typed reaches the prompt |

Messages to customers (follow-ups, reminders) are written with status `held_demo` and never
leave. The phone numbers in a demo are made up.

What a minute of a call costs, line by line, is in [docs/COSTS.md](docs/COSTS.md). A
checklist for showing the demo to someone live is in [docs/DEMO-DAY.md](docs/DEMO-DAY.md).

The mirror needs no Google account to run: see [docs/MIRROR.md](docs/MIRROR.md). The n8n
workflows are described one by one in [n8n/README.md](n8n/README.md).

## Two companies, one set of workflows

`tenants/brasswick.yaml` is a plumber. `tenants/wrenlow.yaml` is a law firm's intake desk:
different hours, one-hour consultations instead of two-hour windows, a different voice, and
its own script (`agent/prompt.wrenlow.md`) that refuses to give legal advice. Both agents
call the same tool webhook and the same SQL functions. Adding a third company is a YAML file
and, if the script needs to differ, a prompt file.

## The rule the whole thing is built around

Every tool the agent can call ends in one SQL function and returns the same shape:

```json
{
  "ok": true,
  "code": "BOOKED",
  "say": "You're booked for Tuesday, December 22nd, between 2 and 4 pm. Your reference is B W 1 0 4 2.",
  "facts": { "ref": "BW1042", "slot_id": "2026-12-22T14:00", "crew": "crew-a" }
}
```

`say` is built from the row that was stored and read back, never from the request. The
prompt allows the agent to confirm something only by reading `say` from a result where `ok`
is true. If the tool fails, times out or returns nothing, the agent says it could not confirm
and leaves a message for a person to call back.

## What the tests show

`make test` runs 120 tests against a real Postgres. Some of them:

- Twenty callers ask for the same window at the same moment. There are two crews. Exactly two
  get it, and the other eighteen are each offered two other times in the same answer.
- The same booking request delivered ten times in parallel books once and gives the same
  answer ten times.
- A workflow that writes straight to the table, skipping the function, still cannot
  double-book a crew. The constraint refuses it.
- A refusal ("I need the area code") can be retried with better input on the same call.
- Only the phone number that booked a visit can move or cancel it. Phone numbers are stored
  as a hash plus the last two digits.
- The checker's database role cannot insert, update or delete anything the front desk owns.
  If someone grants it that access, its health check turns red.
- Every variable the prompt uses is supplied by the tenant file, and every tool the agent has
  matches a database function argument for argument.

Removing the constraint makes the twenty-caller test book all twenty. That was checked by
hand.

`make test-live` runs 18 more against the real n8n workflows over HTTP:

- A request with no signature, a malformed one, one signed with another key, one signed with
  an empty key, and one more than five minutes old in either direction are each refused with
  a 401, leave a row in `security_events`, and never reach a tool.
- A body changed after it was signed is refused.
- The tenant comes from the signed call, so an argument cannot pick another company.
- The transcript Retell sends along with each tool call is not stored.
- The same signed booking request sent twice books once.

`make sim` plays a whole call (area check, open times, book, the same booking again, look
up, cancel) and prints what the agent would say at each step. Locally each step takes about
50 ms. Through the free tunnel, from India, about 170 ms.

## How a tool call travels

```
voice agent ──POST /webhook/retell/tool──▶ Caddy ──▶ n8n W2
                                                      │  W0: HMAC-SHA256 of the raw body + timestamp,
                                                      │      key held in an n8n credential
                                                      ▼
                                           one query: ops.tool_dispatch(call, tool, args)
                                                      │  call row, argument check, the tool,
                                                      │  log row: one transaction
                                                      ▼
                                           { ok, code, say, facts }
```

The path is three steps on purpose. A caller is waiting while it runs. If the database
function fails, the agent gets a sentence offering a call-back and a person gets a task. It
never gets an error page.

The demo can be called from a browser or by phone: the page shows the number while one is
attached. A phone number can be put in front of the same agent in three ways, one of them
free and without a card: see [docs/PHONE.md](docs/PHONE.md). The gate that phone calls pass
through has been tested with a SIP call to the attached number, not yet from a handset.

## Run it

Needs Docker and [uv](https://docs.astral.sh/uv/).

```bash
make test-db    # a throwaway Postgres for the tests
make test
```

The full stack, locally:

```bash
cp .env.example .env      # fill in the four values at the top (openssl rand -hex 24)
make up
make migrate
make tenant
make workflows            # load the n8n workflows and their credentials, switch them on
make sim                  # play a scripted call against them
make test-live
```

Then open http://localhost:8080. To reach it from outside, from your own computer, for free:

| Command | Address | Needs |
|---|---|---|
| `make funnel` | Fixed: `https://<name>.<tailnet>.ts.net`, same after every restart | A free Tailscale account. Two links to click the first time. Nothing to install: Tailscale runs in a container next to Caddy |
| `make host` | Changes each time. Opens a new one by itself after the computer sleeps | `cloudflared`, no account |
| `make tunnel` | Changes each time | `cloudflared`, no account |

Each of them writes the address into `.env`, restarts n8n so webhook links match, and points
the voice agents at it. The computer has to stay awake. A server is described in
[docs/DEPLOY.md](docs/DEPLOY.md).

Only `/webhook/*`, `/api/*` and the page are reachable through Caddy. The n8n editor listens
on localhost only.

## Layout

```
db/migrations/   schema, the booking functions, the checker's tables, roles
tenants/         one YAML file per demo company
agent/           the prompt, tools, post-call fields and settings for the Retell agent
scripts/         migrate, load a tenant, load workflows, deploy the agent, simulator, tunnel
ledger/          the checker service (FastAPI). Reads the front desk's data, never writes it.
                 Also the gate that starts browser calls
n8n/workflows/   W0 verify-retell, W2 tools (more coming)
web/             the page with the call button (the full public page comes later)
tests/           unit tests; tests/live runs against the real workflows
```

## Prior work

Checking what a voice agent said against what it did is not a new idea. These projects do it
and are worth reading: [Overhear](https://github.com/DevanshuNEU/overhear),
[Subpoena](https://github.com/aneesh2411/subpoena),
[voice-agent-ops](https://github.com/harsha-moparthy/voice-agent-ops), and
[Saybooked](https://saybooked.com), which sells read-back before confirming as an API. What
this project adds is the whole operated system in the open: the booking path, the check, the
repair and the evidence together.

## Honest limits

- A fictional company with test calls.
- Postgres is the booking source of truth. Google Calendar will be a mirror, not the source.
- One small server, no high availability.
- How human the voice sounds has not been measured. Any tuning is by ear, on a handful of calls.

## Licence

MIT. See [LICENSE](LICENSE).
