#!/usr/bin/env bash
# Load the workflows in n8n/workflows into the running n8n and switch them on.
# Also creates the credentials they use and tells the database where the mirror is. Safe to run again after any change.
#
#     make workflows
#
# The Retell key is read from RETELL_API_KEY in .env. Until that is set, a random local
# key is made (LOCAL_SIGNING_KEY) so the call simulator can sign requests the same way
# Retell does. Nothing signed with the local key is accepted once the real key is in.
set -euo pipefail
cd "$(dirname "$0")/.."
[ -f .env ] || { echo "No .env here. Copy .env.example to .env first."; exit 1; }

read_env() { grep -E "^$1=" .env | tail -1 | cut -d= -f2- || true; }

KEY="$(read_env RETELL_API_KEY)"
if [ -z "$KEY" ]; then
    KEY="$(read_env LOCAL_SIGNING_KEY)"
    if [ -z "$KEY" ]; then
        KEY="local_dev_$(openssl rand -hex 24)"
        printf '\n# Stands in for the Retell key on this computer until RETELL_API_KEY is set.\nLOCAL_SIGNING_KEY=%s\n' "$KEY" >> .env
    fi
    echo "Signing key: local stand-in (RETELL_API_KEY is empty)"
else
    echo "Signing key: RETELL_API_KEY"
fi
PG_PASSWORD="$(read_env N8N_DB_PASSWORD)"
[ -n "$PG_PASSWORD" ] || { echo "N8N_DB_PASSWORD is empty in .env"; exit 1; }

# The mirror: a calendar and a sheet that copy the bookings. With MIRROR_URL empty the
# checker service's built-in stand-in is used, so the mirror workflows run either way.
MIRROR_SECRET="$(read_env MIRROR_SECRET)"
if [ -z "$MIRROR_SECRET" ]; then
    MIRROR_SECRET="$(openssl rand -hex 24)"
    printf '\n# Shared with the mirror (the stand-in, or your Google Apps Script). See docs/MIRROR.md.\nMIRROR_SECRET=%s\n' "$MIRROR_SECRET" >> .env
    docker compose up -d ledger >/dev/null 2>&1          # so the stand-in knows the secret
fi
MIRROR_URL="$(read_env MIRROR_URL)"
[ -n "$MIRROR_URL" ] && echo "Mirror: $MIRROR_URL" || echo "Mirror: built-in stand-in (MIRROR_URL is empty)"
TELEGRAM_BOT_TOKEN="$(read_env TELEGRAM_BOT_TOKEN)"
TELEGRAM_CHAT_ID="$(read_env TELEGRAM_CHAT_ID)"
if [ -n "$TELEGRAM_BOT_TOKEN" ] && [ -n "$TELEGRAM_CHAT_ID" ]; then
    echo "Owner alerts: Telegram"
else
    echo "Owner alerts: not connected, messages will wait (TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are empty)"
    TELEGRAM_CHAT_ID=""
fi
docker compose exec -T postgres psql -q -U postgres -d frontdesk -v ON_ERROR_STOP=1 \
    -v mirror="${MIRROR_URL:-http://ledger:8000/standin-mirror}" -v chat="$TELEGRAM_CHAT_ID" <<'SQL'
INSERT INTO ops.settings VALUES ('mirror_url', :'mirror') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value;
DELETE FROM ops.settings WHERE key = 'owner_chat_id';
INSERT INTO ops.settings SELECT 'owner_chat_id', :'chat' WHERE :'chat' <> '';
SQL

# The credentials file exists only inside the container, only for the import.
docker compose exec -T -e FDL_KEY="$KEY" -e FDL_PG_PASSWORD="$PG_PASSWORD" \
    -e FDL_MIRROR_SECRET="$MIRROR_SECRET" -e FDL_TELEGRAM="$TELEGRAM_BOT_TOKEN" n8n sh -c '
set -e
umask 077
node -e "
const fs = require(\"fs\");
fs.writeFileSync(\"/tmp/fdl-credentials.json\", JSON.stringify([
  { id: \"fdlPostgres\", name: \"Front desk database (n8n_rw)\", type: \"postgres\",
    data: { host: \"postgres\", port: 5432, database: \"frontdesk\", user: \"n8n_rw\",
            password: process.env.FDL_PG_PASSWORD, ssl: \"disable\" } },
  { id: \"fdlRetellKey\", name: \"Retell webhook key\", type: \"crypto\",
    data: { hmacSecret: process.env.FDL_KEY } },
  { id: \"fdlMirror\", name: \"Mirror secret\", type: \"httpQueryAuth\",
    data: { name: \"secret\", value: process.env.FDL_MIRROR_SECRET } },
].concat(process.env.FDL_TELEGRAM ? [
  { id: \"fdlTelegram\", name: \"Owner alerts bot\", type: \"telegramApi\",
    data: { accessToken: process.env.FDL_TELEGRAM } },
] : [])));
"
trap "rm -f /tmp/fdl-credentials.json" EXIT
n8n import:credentials --input=/tmp/fdl-credentials.json
n8n import:workflow --separate --input=/workflows
# Twice: a workflow that calls another one can only be switched on after the one it calls.
for pass in 1 2; do
    for f in /workflows/*.json; do
        id="$(node -e "console.log(JSON.parse(require(\"fs\").readFileSync(\"$f\", \"utf8\")).id)")"
        # n8n will not switch on a workflow whose credential does not exist yet.
        if [ "$id" = "fdlW11Notify" ] && [ -z "$FDL_TELEGRAM" ]; then
            [ "$pass" = 2 ] && echo "Left off: W11 notify (no Telegram bot yet)"
            continue
        fi
        if [ "$pass" = 1 ]; then
            n8n publish:workflow --id="$id" >/dev/null 2>&1 || true
        else
            n8n publish:workflow --id="$id" >/dev/null 2>&1 && echo "On: $id" || echo "COULD NOT SWITCH ON: $id"
        fi
    done
done
' 2>&1 | grep -v -E "^(Permissions|n8n ready|Could not|$)" || true

# n8n registers webhooks when it starts.
docker compose restart n8n >/dev/null
printf 'Waiting for n8n'
for _ in $(seq 1 60); do
    if docker compose exec -T n8n wget -q -O /dev/null http://127.0.0.1:5678/healthz/readiness 2>/dev/null; then
        echo " ready."; exit 0
    fi
    printf '.'; sleep 2
done
echo " n8n did not come back. Check: docker compose logs --tail=50 n8n"; exit 1
