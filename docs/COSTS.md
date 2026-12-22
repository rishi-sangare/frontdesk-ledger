# What a minute of a call costs

Read from Retell's own bill for the calls on this demo, and from retellai.com/pricing on
22 December 2026. Check the pricing page again before quoting: voice prices move.

**This is a demo.** The figures come from a handful of test calls made by me to two made-up
companies. There is no production traffic behind them.

## Today's setup: 8.3 cents a minute

| Line on the bill | Cents a minute | What it is |
|---|---|---|
| Voice platform | 5.5 | Retell: speech recognition, turn-taking, the link between model, voice and tools |
| Voice | 1.5 | A Retell platform voice |
| Language model | 1.3 | GPT-4.1 mini |
| **Total, browser call** | **8.3** | measured: every call so far was billed at 8.28 |

A booking call runs about two minutes, so about **17 cents a call** (the four full calls
so far: 15.0, 17.0, 17.8 and 19.0 cents). The page shows this split for each call after it
ends.

The prompt is about 2,500 tokens per request. Retell bills extra once a prompt passes 4,000
tokens, so there is room, but a much longer prompt would raise every line above.

## What a phone number adds

| Way to get a number | Monthly | Per minute | Total per minute |
|---|---|---|---|
| The number on this demo: bought from Retell, carried by Telnyx | $2.00 | 3.0 cents, read from the bill | **11.3** |
| Number bought from Retell, carried by Twilio | $2.00 | 1.5 cents, by the pricing page; not measured here | 9.8 |
| Your own number over a SIP trunk | the carrier's fee, about $0.50 to $4 | Retell charges nothing; the carrier charges about 0.3 to 1 cent inbound | **about 8.6 to 9.3** |
| US toll-free from Retell | $5.00 | 6 cents | 14.3 |

The pricing page lists one telephony rate, 1.5 cents, and names Twilio. The demo's number
came from the other carrier Retell sells (Telnyx), and its calls are billed a line called
`us_telnyx_telephony` at 3.0 cents a minute. So a phone call on this demo costs 11.3 cents a
minute, not the 9.8 the pricing page suggests. So far that is read from two short test calls
to the number; it will be read again from a full call made from a handset.

Tested on this account: a call over SIP reached the agent and the bill had the same three
lines as a browser call, with no telephony line.

## What a premium voice adds

| Voice | Cents a minute | Change from today |
|---|---|---|
| Retell platform, Cartesia, Minimax, Fish, Inworld, OpenAI | 1.5 | none |
| ElevenLabs Flash | 4.0 | +2.5 |
| ElevenLabs Multilingual v2 | 6.0 | +4.5 |
| ElevenLabs v3 Conversational, v4 Turbo | 8.0 | +6.5 |
| ElevenLabs v3, v4 | 10.0 | +8.5 |

Voices at 1.5 cents also answer fastest (first sound in about 0.1 s for platform and
Cartesia voices, against 0.5 s or more for ElevenLabs v3 and v4, by Retell's own figures).

## What the model changes

| Model | Cents a minute | Change from today |
|---|---|---|
| GPT-5 nano | 0.16 | -1.1 |
| GPT-6 Luna, Claude 5.5 Haiku | 0.32 | -1.0 |
| GPT-5.6 Luna | 0.64 | -0.7 |
| GPT-4.1 mini (today) | 1.3 | |
| Tell-1 (Retell's own) | 3.5 | +2.2 |
| GPT-4.1 | 4.5 | +3.2 |

**What changes in January.** Retell retires GPT-4.1 mini on 14 January 2027 and moves agents
on it to GPT-5.6 Luna, which is cheaper (about 0.7 cents a minute less). The agent here has
not been run on that model yet. A model change is a behaviour change, so it would go through
the difficult-caller suite ([EVALS.md](EVALS.md)) before it answers a call, not on the day
the old model is switched off.

Small add-ons, 0.5 cents a minute each: cancelling background speech, the colloquial model.

## Three setups

| Setup | Per minute | 1,000 minutes |
|---|---|---|
| Cheapest that still makes sense: platform voice, GPT-5.6 Luna, own SIP trunk | about 8 cents | about $80 |
| Today, by phone on the demo's number | 11.3 cents | $113 plus $2 for the number |
| Premium: ElevenLabs v3 Conversational, GPT-4.1, the demo's number | 21.0 cents | $210 plus $2 |

The voice platform fee, 5.5 cents, is more than half of the cheap setups and does not move
with any choice above. Below that, the only lever is a different platform or volume pricing.

## What that means for a product

Arithmetic from the figures above and from public price pages, not from any customer:

- A small business that takes 300 minutes of calls a month would cost about $25 to serve on
  the cheapest setup above and about $34 on today's phone setup, plus the number.
- Public plans for AI receptionist products work out at very roughly 20 to 50 cents a
  minute (a plan of $49 for 250 minutes is 20 cents; one of $99 for 200 minutes is 50).
  These are from a quick survey in December 2026, not checked line by line: look again
  before quoting one.
- The gap between those two is what pays for everything that is not a call: support, setup,
  failed calls, and the people who call back when the agent cannot help.

## What testing costs

Simulated test conversations are billed too: each side by the message, plus one grading unit
per conversation. The 117 played while building the difficult-caller suite came to $10.17,
about 9 cents each. A full pass of the suite, three times over, is about $8.

## What is not in these numbers

- The booking database, the n8n workflows and the checker. They run on one small computer:
  a fixed cost of a few dollars a month on a small server, not a per-minute one. A tool call
  takes single-digit milliseconds in the database.
- Text messages, call transfers to a person, and outbound calls. This demo does none of them.
- The carrier's side of a toll-free or international number.
- 20 calls at once are included on a pay-as-you-go Retell account. More is a paid add-on.
