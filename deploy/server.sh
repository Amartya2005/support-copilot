#!/usr/bin/env bash
# Install or update the copilot on one Linux server (Ubuntu 22.04/24.04 or Debian 12), as root,
# from a checkout of this repository:
#
#   SITE_ADDRESS=ops.example.com deploy/server.sh
#
# First run: installs Docker, opens only SSH/HTTP/HTTPS, writes .env with fresh secrets, starts
# the stack, pulls the models, seeds the simulated systems and the demo staff, indexes the
# knowledge base, and prints the staff password once. Later runs: rebuild, restart, re-index.
# Point the domain's DNS (an A record) at this server before the first run, so Caddy can get
# its certificate. MODELS_CONFIG_PATH picks the models: config/models.cpu.yaml (the default
# here, no GPU) or config/models.yaml (a GPU with 8 GB or more). On an ARM server (Oracle
# Cloud's free Ampere A1, for one) deploy/compose.arm.yml is added by itself.
set -euo pipefail
cd "$(dirname "$0")/.."

log() { printf '\n==> %s\n' "$*"; }
secret() { openssl rand -hex "${1:-24}"; }

if ! command -v docker >/dev/null || ! docker compose version >/dev/null 2>&1; then
  log "Installing Docker"
  curl -fsSL https://get.docker.com | sh
fi

if command -v ufw >/dev/null && ufw status >/dev/null 2>&1 && [ ! -f /etc/iptables/rules.v4 ]; then
  log "Firewall: SSH, HTTP and HTTPS only"
  ufw allow OpenSSH >/dev/null
  ufw allow 80/tcp >/dev/null
  ufw allow 443/tcp >/dev/null
  ufw allow 443/udp >/dev/null
  ufw --force enable >/dev/null
elif [ -f /etc/iptables/rules.v4 ]; then
  # Oracle Cloud's images keep their own iptables rules (SSH only) instead of ufw: open HTTP
  # and HTTPS above their final REJECT, and save so it survives a reboot. The cloud side
  # (the subnet's security list) must allow 80 and 443 too.
  log "Firewall: opening HTTP and HTTPS in iptables"
  for rule in "-p tcp --dport 80" "-p tcp --dport 443" "-p udp --dport 443"; do
    # shellcheck disable=SC2086
    iptables -C INPUT $rule -m state --state NEW -j ACCEPT 2>/dev/null ||
      iptables -I INPUT 5 $rule -m state --state NEW -j ACCEPT
  done
  command -v netfilter-persistent >/dev/null && netfilter-persistent save >/dev/null
fi

first_run=false
if [ ! -f .env ]; then
  : "${SITE_ADDRESS:?set SITE_ADDRESS to the domain that points at this server}"
  log "Writing .env with fresh secrets"
  umask 077
  cat > .env <<ENV
SITE_ADDRESS=${SITE_ADDRESS}
MODELS_CONFIG_PATH=${MODELS_CONFIG_PATH:-config/models.cpu.yaml}
OWNER_DB_PASSWORD=$(secret)
APP_DB_PASSWORD=$(secret)
MOCK_DB_PASSWORD=$(secret)
JWT_SECRET=$(secret 48)
ENV
  first_run=true
fi

overlays=(-f docker-compose.yml -f deploy/compose.public.yml)
case "$(uname -m)" in
  aarch64|arm64) overlays+=(-f deploy/compose.arm.yml) ;;   # no TEI image for ARM
esac
compose() { docker compose "${overlays[@]}" "$@"; }

log "Building and starting the stack"
compose up -d --build --remove-orphans

log "Pulling the models (the first time this downloads several GB)"
models=$(grep -E '^MODELS_CONFIG_PATH=' .env | cut -d= -f2)
for m in $(grep -oE 'model: [^ ]+' "${models:-config/models.yaml}" | awk '{print $2}' | grep -v / | sort -u); do
  compose exec -T ollama ollama pull "$m"
done

if $first_run; then
  log "Seeding the simulated systems and the demo staff"
  compose run --rm -T migrate copilot seed
  staff_password=$(secret 12)
  compose run --rm -T -e STAFF_PASSWORD="$staff_password" migrate copilot seed-staff --password-env STAFF_PASSWORD
fi

log "Indexing the knowledge base"
compose run --rm -T worker copilot ingest

site=$(grep -E '^SITE_ADDRESS=' .env | cut -d= -f2)
log "Done: https://${site}"
if $first_run; then
  echo "Every demo staff account (e.g. max.manager@copilot.example) has this password:"
  echo "  ${staff_password}"
  echo "It is not stored anywhere; change it with: docker compose run --rm migrate copilot seed-staff"
fi
