# Front Desk Ledger

An open AI front desk for a plumbing company that does not exist, built so that it has to
prove what it did.

The voice agent (Retell) can only tell a caller "you're booked" by reading a sentence that
came back from a booking that was written and read back. A separate checker then compares
what callers were told with what actually exists, a repair workflow fixes what slipped
through, and a public page shows the evidence.

**Status: work in progress.** Brasswick Plumbing & Heating is a made-up company. There are no
clients and no production traffic here.

## What works today

| Piece | State |
|---|---|
| Booking database (Postgres) with a no-double-booking constraint | Done, tested |
| Booking protocol: 8 tools, each returns `{ok, code, say, facts}` | Done, tested |
| Idempotent retries (the same request twice books once) | Done, tested |
| Two database roles so the checker cannot change what it checks | Done, tested |
| Agent prompt, tools and post-call fields as files in `agent/` | Written, dry run only |
| Docker Compose: Caddy, Postgres, n8n, checker service | Runs locally |
| n8n workflows (signed webhooks, tools, mirror to Google Calendar) | Not built yet |
| A phone number you can call | Not yet |
| Checker (said vs did), repair workflow, public page | Not built yet |
| Fault injection, release gate, experiment | Not built yet |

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

`make test` runs 42 tests against a real Postgres. Some of them:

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
curl http://localhost:8080/healthz
```

Only `/webhook/*`, `/api/*` and the page are reachable through Caddy. The n8n editor listens
on localhost only.

## Layout

```
db/migrations/   schema, the booking functions, the checker's tables, roles
tenants/         one YAML file per demo company
agent/           the prompt, tools, post-call fields and settings for the Retell agent
scripts/         migrate, load a tenant, build and deploy the agent
ledger/          the checker service (FastAPI). Reads the front desk's data, never writes it
n8n/             workflows (coming)
web/             the public page (placeholder)
tests/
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
- The agent deploy script has only been dry-run so far. It has not been run against Retell.
