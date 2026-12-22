# The workflows

Eleven workflows, each a JSON file you can import into n8n (Workflows > Import from file) or
load all at once with `make workflows`. Every one opens with a note that says what it does
and how it fails. None contains a secret: keys live in n8n credentials.

| File | Trigger | In one line |
|---|---|---|
| `w0-verify-retell.json` | called by W2 and W4 | Checks Retell's signature on the raw body, refuses anything older than five minutes |
| `w2-tools.json` | webhook `retell/tool` | Every tool the voice agent has. One database function, one answer |
| `w3-mirror-outbox.json` | every 30 s | Copies bookings to a calendar and a sheet, records the read-back |
| `w4-post-call.json` | webhook `retell/events` | Stores each call event once, fills in duration, cost and speed |
| `w5-repair.json` | every 10 s | Fixes promises the checker found broken, or hands them to a person |
| `w6-follow-ups.json` | called by W4 | Three nudges with Wait nodes, stop conditions checked before each |
| `w7-reminders-digest.json` | every 10 min | Queues visit reminders and the owner's daily digest |
| `w8-lead-callback.json` | webhook `lead` | "Call me back" form: stores the lead and the consent sentence. The page no longer shows the form; the webhook and its gate test remain |
| `w9-drift-watch.json` | every 5 min | Compares the calendar with the bookings |
| `w10-global-error.json` | n8n error trigger | Turns any workflow failure into an incident |
| `w11-notify.json` | every 20 s | Sends queued owner messages on Telegram |

## Three that work on their own

If you only want one idea from this project, these three are the ones worth lifting:

**Verify a Retell webhook in n8n (`w0`).** The webhook node must keep the raw body, because
the signature covers the exact bytes. The digest is HMAC-SHA256 of the raw body followed by
the millisecond timestamp, with the API key as the secret. Compare in constant time and
refuse old timestamps. Replace the last Postgres node with anything that remembers digests
for fifteen minutes if you want replay protection without a database.

**An outbox instead of calling Google inside the call (`w3`).** The booking and its two
mirror rows are written in one transaction. A separate workflow leases due rows with
`FOR UPDATE SKIP LOCKED`, pushes the next attempt out before making the request, and only
marks a row done when what the other side read back matches. To reuse it you need the
`ops.outbox` table and the two functions `ops.outbox_claim` and `ops.outbox_result`.

**A follow-up sequence that checks before it sends (`w6`).** Loop Over Items, a Wait node,
then one query that decides whether to stop. The decision is made at send time from current
data, not when the sequence was planned.

## Credentials they expect

| Name | Type | Used by |
|---|---|---|
| Front desk database (n8n_rw) | Postgres | everything |
| Retell webhook key | Crypto (HMAC secret) | W0 |
| Mirror secret | Query Auth, parameter `secret` | W3, W9 |
| Owner alerts bot | Telegram | W11 |

`make workflows` creates the first three from `.env`. The Telegram one is created when
`TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` are set, and W11 stays off until then.
