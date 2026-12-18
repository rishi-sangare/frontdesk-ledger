#!/usr/bin/env bash
# Give the stack running on this computer a public HTTPS address, for free.
# Uses a Cloudflare quick tunnel: no account, no card, no domain.
#
#     make up        (once)
#     make tunnel    (leave it running; Ctrl-C closes the public address)
#
# The address is new every time this starts. The script writes it into .env and
# restarts n8n so webhook links match. After that, `make agent-deploy` points the
# voice agent at the new address.
set -euo pipefail
cd "$(dirname "$0")/.."

command -v cloudflared >/dev/null 2>&1 || { echo "cloudflared is not installed. Install it with: brew install cloudflared"; exit 1; }
[ -f .env ] || { echo "No .env here. Copy .env.example to .env first."; exit 1; }

PORT="$(grep -E '^HTTP_PORT=' .env | tail -1 | cut -d= -f2)"
PORT="${PORT:-8080}"
curl -fsS --max-time 5 "http://localhost:$PORT/healthz" >/dev/null 2>&1 \
    || { echo "Nothing is answering on http://localhost:$PORT. Run 'make up' first."; exit 1; }

LOG="$(mktemp)"
cloudflared tunnel --no-autoupdate --url "http://localhost:$PORT" >"$LOG" 2>&1 &
PID=$!
trap 'kill "$PID" 2>/dev/null || true; rm -f "$LOG"; echo; echo "Tunnel closed. The public address no longer works."' EXIT
# On a Mac, stop the computer going to sleep for as long as the tunnel is open.
if command -v caffeinate >/dev/null 2>&1; then caffeinate -i -w "$PID" & fi

URL=""
for _ in $(seq 1 60); do
    URL="$(grep -o 'https://[a-z0-9-]*\.trycloudflare\.com' "$LOG" | head -1 || true)"
    [ -n "$URL" ] && break
    kill -0 "$PID" 2>/dev/null || { echo "cloudflared stopped:"; cat "$LOG"; exit 1; }
    sleep 1
done
[ -n "$URL" ] || { echo "No tunnel address after 60 seconds:"; cat "$LOG"; exit 1; }
HOST="${URL#https://}"

set_env() {   # replace the line if the key exists, otherwise add it
    if grep -q -E "^$1=" .env; then
        sed -i.bak -E "s|^$1=.*|$1=$2|" .env && rm -f .env.bak
    else
        echo "$1=$2" >> .env
    fi
}
set_env WEBHOOK_BASE_URL "$URL"
set_env PUBLIC_HOST "$HOST"
set_env PUBLIC_PROTOCOL https
docker compose up -d n8n >/dev/null 2>&1

# A new address takes a while to start resolving. Ask a public resolver rather than this
# computer's own, which would remember "no such name" from a lookup made too early.
ok=""
sleep 5
for _ in $(seq 1 40); do
    if curl -fsS --max-time 8 --doh-url https://1.1.1.1/dns-query "$URL/healthz" >/dev/null 2>&1; then ok=1; break; fi
    sleep 3
done

echo
echo "Public address:  $URL"
if [ -n "$ok" ]; then
    echo "Checked from outside: $URL/healthz answers."
else
    echo "The address did not answer within two minutes. Stop this (Ctrl-C) and run 'make tunnel' again."
fi
echo "It works while this window stays open and this computer is on (lid open, plugged in)."
# The voice agent has to be told the new address every time it changes.
if grep -q -E '^RETELL_API_KEY=.+' .env && [ -f agent/.deployed.json ]; then
    echo "Pointing the voice agent at this address..."
    make agent-deploy 2>&1 | tail -2
else
    echo "When the Retell key is in .env, 'make agent-deploy' points the voice agent at this address."
fi
# A quick tunnel does not survive the computer sleeping: cloudflared keeps running but the
# address is gone. Check from outside every 30 seconds and stop after two minutes of silence
# while the stack itself still answers, so `make host` can open a new address.
misses=0
while kill -0 "$PID" 2>/dev/null; do
    sleep 30
    if curl -fsS --max-time 10 --doh-url https://1.1.1.1/dns-query "$URL/healthz" >/dev/null 2>&1; then
        misses=0
    elif curl -fsS --max-time 5 "http://localhost:$PORT/healthz" >/dev/null 2>&1; then
        misses=$((misses + 1))
        [ "$misses" -ge 4 ] && { echo "$(date '+%H:%M') $URL stopped answering (did the computer sleep?)."; exit 75; }
    fi
done
