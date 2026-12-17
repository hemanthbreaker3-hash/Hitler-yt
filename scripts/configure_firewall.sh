#!/usr/bin/env bash
# Safe UFW firewall configuration for the streaming web app & Telegram bot VPS.
# Usage: sudo bash scripts/configure_firewall.sh [--dry-run]
set -euo pipefail

DRY_RUN=0
if [[ "${1:-}" == "--dry-run" ]]; then
  DRY_RUN=1
  echo "[DRY-RUN] No firewall rules will be applied."
fi

run() {
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "  -> $*"
  else
    "$@"
  fi
}

if [[ "$DRY_RUN" -eq 0 && "$(id -u)" -ne 0 ]]; then
  echo "Please run as root (sudo bash scripts/configure_firewall.sh)." >&2
  exit 1
fi

if [[ "$DRY_RUN" -eq 0 ]] && ! command -v ufw >/dev/null 2>&1; then
  echo "Installing ufw..."
  apt-get update -y && apt-get install -y ufw
fi

echo "Configuring UFW defaults..."
run ufw default deny incoming
run ufw default allow outgoing

echo "Allowing SSH with rate limiting (prevents brute force)..."
run ufw limit 22/tcp comment "SSH rate-limited"

echo "Allowing HTTP/HTTPS & QUIC/HTTP3 for legitimate web & streaming traffic..."
run ufw allow 80/tcp comment "HTTP / ACME"
run ufw allow 443/tcp comment "HTTPS"
run ufw allow 443/udp comment "HTTP3 QUIC"

echo "Blocking direct external access to internal backend/database ports..."
run ufw deny 8000/tcp comment "Block direct FastAPI port"
run ufw deny 6379/tcp comment "Block direct Redis port"
run ufw deny 27017/tcp comment "Block direct MongoDB port"

echo "Enabling UFW..."
run ufw --force enable
run ufw status verbose
