# Running it where the world can reach it

Two ways. Both cost nothing.

| | Needs | Address | Stays up when |
|---|---|---|---|
| **A. Your own computer + free tunnel** | nothing: no account, no card, no domain | new one each start | the computer is on and the tunnel is open |
| **B. Oracle Cloud Always Free server** | a credit card and phone number at sign-up | fixed | always |

## A. Your own computer + free tunnel (no card)

```bash
make up
make tunnel
```

`make tunnel` opens a Cloudflare quick tunnel to the stack, prints a public `https://` address,
writes it into `.env`, restarts n8n so webhook links match, and checks the address from
outside. Leave it running. Ctrl-C closes the address. Then `make agent-deploy` points the
voice agent at it.

Only the public paths are reachable through it (`/webhook/*`, `/api/*`, `/healthz`, the
page). The n8n editor is not.

Limits, from [Cloudflare's page on quick tunnels](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/do-more-with-tunnels/trycloudflare/), read 18 Dec 2026:

- "Quick Tunnels are for testing and development." No uptime guarantee.
- The address changes every time the tunnel starts.
- Up to 200 requests in flight at once. More get a 429.
- No Server-Sent Events.

Checked on 18 Dec 2026 from a Mac: `/healthz`, `/api/v1/summary` and the page answered
through the public address; n8n editor paths returned 404.

Other free hosts looked at on the same day, from their own docs:

| Host | Why not |
|---|---|
| Hugging Face Spaces | Docker Spaces now need a paid plan |
| Render free | Sleeps after 15 minutes idle, about a minute to wake. A live call cannot wait that long. Free Postgres expires after 30 days |
| ngrok free | Works, no card, one fixed address. Needs an account. 1 GB and 20,000 requests a month, and a warning page in front of browser visits |

## B. Oracle Cloud Always Free server

The parts that have to be running all the time (Postgres, n8n, the checker, Caddy) can also
live on one small server. Oracle's Always Free tier gives one at no cost, but sign-up asks for
a credit card.

Facts below were read from Oracle's documentation on 18 Dec 2026. Recheck them if this is
much later.

| Fact | Source |
|---|---|
| Free ARM server: up to 2 OCPUs and 12 GB memory in total, for the life of the account | [Always Free Resources](https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm) |
| Sign-up needs a mobile number and a credit card. The card is not charged unless you upgrade the account | [Free Tier](https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier.htm) |
| The server can only be created in the home region you pick at sign-up, and that cannot be changed later | same |
| An idle server may be reclaimed: over 7 days, CPU, network and memory use all under 20% | Always Free Resources |
| "Out of host capacity" means the free shape is temporarily unavailable in that region | same |

## 1. Create the Oracle account (you do this)

1. Go to https://www.oracle.com/cloud/free/ and start the sign-up.
2. **Home region: pick a US region**, in this order of preference: US West (Phoenix),
   US West (San Jose), US East (Ashburn). The voice platform calls this server during a live
   call, so a US server answers faster than one in India. You cannot change this later.
3. Enter your phone number and card when asked. Do not upgrade to "Pay As You Go".

## 2. Create the server

Console menu > Compute > Instances > **Create instance**.

| Setting | Value |
|---|---|
| Name | `frontdesk` |
| Image | Canonical Ubuntu 24.04 |
| Shape | Ampere > **VM.Standard.A1.Flex**, **2 OCPUs, 6 GB memory** |
| Network | Create a new virtual cloud network, public subnet, **assign a public IPv4 address** |
| SSH keys | "Paste public keys", and paste the contents of `~/.ssh/frontdesk_oracle.pub` from your Mac (see below) |
| Boot volume | leave the default |

Make a key just for this server first, on your Mac:

```bash
ssh-keygen -t ed25519 -f ~/.ssh/frontdesk_oracle -C frontdesk-oracle
```

Why 6 GB and not the full 12: the stack uses about 1.5 to 2 GB. On a 12 GB server that is
under 20% memory use, which is one of the three conditions for an idle server being
reclaimed. On 6 GB it stays above 20%.

If you see "Out of host capacity", try another availability domain in the same form, or try
again in a few hours.

When it is running, copy its **public IP address**.

## 3. Open the web ports in Oracle's network

Console > Networking > Virtual cloud networks > your network > the public subnet >
**Default Security List** > Add Ingress Rules. Add two rules:

| Source CIDR | Protocol | Destination port |
|---|---|---|
| 0.0.0.0/0 | TCP | 80 |
| 0.0.0.0/0 | TCP | 443 |

(The setup script opens the same ports on the server itself. Both are needed.)

## 4. A free hostname

HTTPS needs a name, not just an IP address.

1. Go to https://www.duckdns.org and sign in.
2. Create a subdomain, for example `desk-yourname`, and set its IP to the server's public IP.

Your address is then `desk-yourname.duckdns.org`.

## 5. Copy the project and start it

On your Mac, in the project folder:

```bash
make ship HOST=ubuntu@<server ip> KEY=~/.ssh/frontdesk_oracle
```

Then log in and run the setup:

```bash
ssh -i ~/.ssh/frontdesk_oracle ubuntu@<server ip>
cd frontdesk-ledger && ./scripts/server_setup.sh desk-yourname.duckdns.org
```

The script installs Docker, opens ports 80 and 443 on the server, creates `.env` with new
random passwords, starts everything, sets up the database, and checks that
`https://desk-yourname.duckdns.org/healthz` answers. It is safe to run again.

## 6. Reaching the n8n editor

The editor is not public. Open a tunnel from your Mac and use it locally:

```bash
ssh -i ~/.ssh/frontdesk_oracle -L 5678:127.0.0.1:5678 ubuntu@<server ip>
```

Then open http://localhost:5678 on your Mac.

## Updating later

```bash
make ship HOST=ubuntu@<server ip> KEY=~/.ssh/frontdesk_oracle
ssh -i ~/.ssh/frontdesk_oracle ubuntu@<server ip> 'cd frontdesk-ledger && ./scripts/server_setup.sh desk-yourname.duckdns.org'
```

## Status of this guide

The firewall step was tested in a container against rules shaped like Oracle's. The script as
a whole has not been run on a real Oracle server yet.
