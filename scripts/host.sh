#!/usr/bin/env bash
# Keep the stack on a public address until this is stopped (Ctrl-C).
#
#     make host
#
# Opens a free Cloudflare quick tunnel, points both voice agents at it, and opens a new one
# whenever the address dies, for example after the computer has been asleep. The address
# changes each time; the current one is always in .env as WEBHOOK_BASE_URL.
# Keep the lid open and the charger in: a sleeping computer answers nobody.
set -uo pipefail
cd "$(dirname "$0")/.."
trap 'echo; echo "Hosting stopped."; exit 0' INT TERM
while true; do
    ./scripts/tunnel.sh
    echo "$(date '+%H:%M') Opening a new address in 10 seconds..."
    sleep 10
done
