# Showing it live

For when someone will call the demo while you watch together. The stack runs on one
computer, so most of this is making sure that computer is awake and reachable.

## The hour before

Run these from the project folder. Each one should say what is written next to it.

| Check | Command | Should say |
|---|---|---|
| On mains power | `pmset -g batt` | `AC Power` |
| Will not sleep | `caffeinate -dims &` | nothing; leave the terminal open, lid open |
| Docker is up | `colima status` | `colima is running` |
| All five services | `docker compose --profile funnel ps` | caddy, ledger, n8n, postgres, tailscale all `Up` |
| Public address answers | `curl -s https://<your address>/healthz` | `{"status":"ok","migrations":9}` |
| Everything end to end | `make gate BASE=https://<your address>` | `Gate passed.` (9 of 9, about a minute) |
| Voice credit | Retell dashboard, Billing | enough for the calls you expect, at about 8 to 10 cents a minute |
| One real call | call it yourself, book a visit | the call shows under Latest call, stamped Kept, with its cost |

If the address does not answer: `make up`, then `make funnel`, then the gate again.

Then set the screen up:

1. Open `https://<your address>/#latest` in a clean browser window. It opens on the
   Latest call panel.
2. In a second tab, open an earlier good call with `/?call=<call id>#latest`, in case the
   live one goes wrong. The call id is in the Retell dashboard under Call History.
3. Turn on Do Not Disturb. Close anything you would not want on a shared screen.

## While they call

Share the first tab. The Latest call panel fills in by itself every three seconds:

1. `call answered`, with the tag Phone call or Browser call.
2. One line per tool as the agent uses it: service area, open times, the booking.
3. When they hang up: the checker's line, then what was said next to what was found, and
   the stamp.
4. The cost of that call and the cents per minute, split the way the voice platform billed it.

Things worth asking a caller to try, because the agent handles each one differently:

- A visit for a leak in ZIP 43215 (the normal path: it reads details back before booking).
- A ZIP code outside the area, for example 90210.
- A price that is not on the list ("how much to replace a water heater?").
- "Are you a real person?"
- Interrupting it, or changing the day halfway through.
- A gas smell (it books nothing and says so).

## Showing a repair

Faults can only be armed on a browser call, because they travel in that call's signed
metadata. Choose "Lose my booking", make a short booking call yourself, and hang up. The
panel shows Broken, then the repair workflow's steps, then Repaired, usually within
15 seconds.

## If something fails

| What fails | Do this |
|---|---|
| The phone number | Send the page link. "Call from your browser" reaches the same agent, tools and checks |
| The call connects but the agent is silent | Hang up and call again once. Then check the Retell dashboard for credit |
| The page is not updating | Reload it. Check `curl -s https://<your address>/healthz` |
| The address is down | `make up && make funnel`. It takes one to two minutes |
| Everything | Show the earlier call in the second tab and say plainly that the live stack is down |

## Being straight about what this is

Brasswick Plumbing & Heating and Wrenlow Legal are made up. Every call on the ledger is a
test call. Say so before anyone asks.
