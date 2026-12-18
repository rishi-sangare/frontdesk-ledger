#!/usr/bin/env bash
# Set up Front Desk Ledger on a fresh Ubuntu 24.04 server (tested layout: Oracle Cloud
# Always Free, Ampere A1). Run it from the project folder on the server:
#
#     ./scripts/server_setup.sh desk-yourname.duckdns.org
#
# Safe to run again: it skips what is already done and never overwrites .env.
set -euo pipefail

DOMAIN="${1:?usage: ./scripts/server_setup.sh <hostname, e.g. desk-yourname.duckdns.org>}"
cd "$(dirname "$0")/.."

say() { printf '\n==> %s\n' "$*"; }

say "1/5 Docker"
if ! command -v docker >/dev/null 2>&1; then
    sudo apt-get update -y
    sudo apt-get install -y ca-certificates curl
    sudo install -m 0755 -d /etc/apt/keyrings
    sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
    sudo chmod a+r /etc/apt/keyrings/docker.asc
    echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo "$VERSION_CODENAME") stable" \
        | sudo tee /etc/apt/sources.list.d/docker.list >/dev/null
    sudo apt-get update -y
    sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-compose-plugin
    sudo usermod -aG docker "$USER" || true
else
    echo "already installed: $(docker --version)"
fi

say "2/5 Firewall on the server (ports 80 and 443)"
# Oracle's Ubuntu images reject everything except SSH. The rule has to go above the REJECT line.
for port in 80 443; do
    if sudo iptables -C INPUT -p tcp --dport "$port" -j ACCEPT 2>/dev/null; then
        echo "port $port already open"
    else
        line="$(sudo iptables -L INPUT --line-numbers -n | awk '$2 == "REJECT" {print $1; exit}')"
        if [ -n "$line" ]; then
            sudo iptables -I INPUT "$line" -p tcp --dport "$port" -j ACCEPT
        else
            sudo iptables -A INPUT -p tcp --dport "$port" -j ACCEPT
        fi
        echo "opened port $port"
    fi
done
if command -v netfilter-persistent >/dev/null 2>&1; then
    sudo netfilter-persistent save >/dev/null
fi

say "3/5 Settings (.env)"
if [ -f .env ]; then
    echo ".env exists, leaving it alone"
else
    umask 077
    {
        echo "POSTGRES_PASSWORD=$(openssl rand -hex 24)"
        echo "N8N_DB_PASSWORD=$(openssl rand -hex 24)"
        echo "LEDGER_DB_PASSWORD=$(openssl rand -hex 24)"
        echo "N8N_ENCRYPTION_KEY=$(openssl rand -hex 24)"
        echo "SITE_ADDRESS=$DOMAIN"
        echo "HTTP_PORT=80"
        echo "HTTPS_PORT=443"
        echo "WEBHOOK_BASE_URL=https://$DOMAIN"
        echo "PUBLIC_HOST=$DOMAIN"
        echo "PUBLIC_PROTOCOL=https"
        echo "N8N_SECURE_COOKIE=false"   # the editor is only reachable through an SSH tunnel on localhost
        echo "RETELL_API_KEY="
    } > .env
    echo "created .env with new random passwords (they never leave this server)"
fi

say "4/5 Start everything"
sudo docker compose up -d --build
sudo docker compose run --rm tools scripts/migrate.py --roles
for f in tenants/*.yaml; do
    sudo docker compose run --rm tools scripts/load_tenant.py "$f"
done

say "5/5 Check"
ok=""
for _ in $(seq 1 30); do
    if curl -fsS --max-time 5 --resolve "$DOMAIN:443:127.0.0.1" "https://$DOMAIN/healthz" 2>/dev/null; then
        ok=1; echo; break
    fi
    sleep 4
done
if [ -n "$ok" ]; then
    echo "Front Desk Ledger is up at https://$DOMAIN"
else
    echo "The checker did not answer over HTTPS yet. Usual causes:"
    echo "  - $DOMAIN does not point at this server's public IP yet"
    echo "  - ports 80 and 443 are not open in the Oracle security list (see docs/DEPLOY.md, step 4)"
    echo "Logs: sudo docker compose logs --tail=50 caddy ledger"
    exit 1
fi
