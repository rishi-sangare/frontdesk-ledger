# Giving the demo a phone number

The agent is reached from a browser by default. There are three ways to put an ordinary
phone number in front of it. All three end at the same agent, tools and checks, and all
three pass the same gate first: per-caller and per-day limits, and the company facts the
agent starts the call with. The caller's own number is used only to count calls, as a hash
that changes every day. It is not stored and, in the third way, not passed on at all.

| Way | Needs | State |
|---|---|---|
| 1. A number bought from Retell | a payment method on the Retell account, $2 a month | in use on the demo; tested with a SIP call to the bought number, not yet from a handset |
| 2. Your own number, forwarded by a SIP carrier | a carrier account that can forward to a SIP address | same gate as 1, tested the same way |
| 3. LiveKit Cloud's free US number, bridged here | a free LiveKit Cloud account, no card | written from LiveKit's documentation and unit-tested; **not yet tried on a real call** |

After any of them, put the number in `.env` so the page shows it, then restart the ledger:

```
PHONE_NUMBERS=brasswick=+1XXXXXXXXXX
```

```bash
docker compose up -d ledger
```

## 1. A number bought from Retell

1. Retell dashboard, Billing: add a payment method.
2. Phone Numbers, Buy number: choose a US number.
3. On that number set **Inbound webhook URL** to `https://<your address>/api/v1/inbound-call`.
   Leave the inbound agent empty, so a call is only answered when the gate says so.
4. Put the number in `.env` as above. Call it.

Retell signs the webhook with the API key that has the "webhook" badge, which is the one
already in `.env`. An unsigned request, or one older than five minutes, gets a 401.

## 2. Your own number over SIP

1. In the Retell dashboard: Phone Numbers, Add, Import via SIP trunking. Enter the number
   in +1 form and the carrier's termination address. Importing needs no payment method.
2. Set the same **Inbound webhook URL** on it as in way 1.
3. At the carrier, forward the number to `sip:+1XXXXXXXXXX@sip.retellai.com` (TCP).
4. Put the number in `.env`. Call it.

## 3. LiveKit Cloud's free number

LiveKit's free plan includes one US local number and 50 inbound minutes a month. It cannot
forward a call by itself, so the ledger joins the two halves: LiveKit tells it a caller has
arrived, it registers a call with Retell, and it asks LiveKit to dial Retell's SIP address
into the same room.

1. Create a project at cloud.livekit.io.
2. Telephony, Phone numbers: get the free US number.
3. Telephony, Dispatch rules, Create: type **Individual**, room prefix `call`. Then on the
   phone number choose Assign dispatch rule and pick it.
4. Settings, Webhooks, Add: URL `https://<your address>/api/v1/livekit`, signed with the
   API key you will use below.
5. Settings, API keys: create a key. Paste three lines into `.env` yourself:

   ```
   LIVEKIT_URL=wss://<your project>.livekit.cloud
   LIVEKIT_API_KEY=...
   LIVEKIT_API_SECRET=...
   PHONE_NUMBERS=brasswick=+1XXXXXXXXXX
   ```

6. `docker compose up -d ledger`, then call the number.

If a call does not connect, `docker compose logs --tail=50 ledger` says which half failed:
`phone bridge failed: platform ...` is Retell, `bridge ...` is LiveKit.

When either side hangs up, the ledger closes the room so the other side is hung up too.
The 50 minutes are a hard limit: after them LiveKit refuses calls until the next month.

## What was tested, and how

On 22 December 2026, on a Retell account with trial credit and no payment method:

- a SIP call to a registered call id was answered and the agent spoke its greeting;
- a number imported over SIP called the gate, the gate's answer was used, the call was
  stored with its company, its cost and the last two digits of the caller's number, and it
  appeared on the page as a phone call.

Later the same day, after a payment method was added and a US number was bought from Retell
(way 1), a SIP call to that number called the gate and was answered and stored the same way.

All three were placed with a bare SIP client and no audio. A call from a real handset through
a real carrier has not been made yet.
