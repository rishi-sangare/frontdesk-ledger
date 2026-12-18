#!/usr/bin/env bash
# Put the stack on a fixed public https address, free, through Tailscale Funnel.
#
#     make up        (once)
#     make funnel
#
# The address stays the same across restarts: https://<name>.<your-tailnet>.ts.net
# Tailscale runs in a container next to Caddy, so nothing is installed on this computer.
# The first run prints a sign-in link, and a second link to allow Funnel on the account.
# Both are clicked once by the account owner. No card is asked for on the free plan.
#
# The computer still has to be on and awake: a sleeping computer answers nobody.
set -euo pipefail
cd "$(dirname "$0")/.."
[ -f .env ] || { echo "No .env here. Copy .env.example to .env first."; exit 1; }
NAME="$(grep -E '^TS_HOSTNAME=' .env | tail -1 | cut -d= -f2 || true)"; NAME="${NAME:-frontdesk-ledger}"
ts() { docker compose --profile funnel exec -T tailscale tailscale "$@"; }

docker compose --profile funnel up -d tailscale >/dev/null 2>&1
for _ in $(seq 1 20); do ts version >/dev/null 2>&1 && break; sleep 1; done

if ! ts status >/dev/null 2>&1; then
    echo "Sign in to Tailscale with the link below. This waits until you have."
    ts up --hostname="$NAME"
fi
# Prints a link and waits if Funnel is not allowed on the account yet. Safe to repeat.
ts funnel --bg 80 >/dev/null

HOST="$(ts status --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))')"
URL="https://$HOST"

set_env() {   # replace the line if the key exists, otherwise add it
    if grep -q -E "^$1=" .env; then
        sed -i.bak -E "s|^$1=.*|$1=$2|" .env && rm -f .env.bak
    else
        echo "$1=$2" >> .env
    fi
}
CHANGED=""
[ "$(grep -E '^WEBHOOK_BASE_URL=' .env | tail -1 | cut -d= -f2 || true)" = "$URL" ] || CHANGED=1
set_env WEBHOOK_BASE_URL "$URL"
set_env PUBLIC_HOST "$HOST"
set_env PUBLIC_PROTOCOL https
docker compose up -d n8n >/dev/null 2>&1

# The first certificate for a new name takes a minute or two. Ask public resolvers rather
# than this computer's own, and more than one: a resolver asked too early remembers
# "no such name" for five minutes.
ok=""
for _ in $(seq 1 60); do
    for dns in https://dns.google/dns-query https://1.1.1.1/dns-query; do
        if curl -fsS --max-time 10 --doh-url "$dns" "$URL/healthz" >/dev/null 2>&1; then ok=1; break 2; fi
    done
    sleep 5
done
echo "Public address:  $URL"
[ -n "$ok" ] && echo "Checked from outside: it answers." || echo "It did not answer within five minutes. Run 'make funnel' again."

if [ -n "$CHANGED" ] && grep -q -E '^RETELL_API_KEY=.+' .env && [ -f agent/.deployed.json ]; then
    echo "Pointing the voice agents at this address..."
    make agent-deploy 2>&1 | tail -2
fi
