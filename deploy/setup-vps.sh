#!/usr/bin/env bash
set -euo pipefail

# 5-Minute 24/7 VPS Bootstrap (Ubuntu/Debian — Oracle Cloud Always Free / Vultr / DO / Hetzner)
# Use Singapore, Tokyo, or EU region to avoid Binance US HTTP 451.

SUDO=""
if [ "$(id -u)" -ne 0 ]; then
  SUDO="sudo"
fi

# Add 2GB swap on 1GB VMs (e.g. Oracle Cloud Always-Free E2.1.Micro) so Next.js builds never OOM
MEM_MB=$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)
if [ "$MEM_MB" -lt 2000 ] && [ ! -f /swapfile ]; then
  echo "[BTCPERP.OS] Low RAM detected (${MEM_MB}MB). Adding 2GB swapfile..."
  $SUDO fallocate -l 2G /swapfile || $SUDO dd if=/dev/zero of=/swapfile bs=1M count=2048
  $SUDO chmod 600 /swapfile
  $SUDO mkswap /swapfile
  $SUDO swapon /swapfile
  echo '/swapfile none swap sw 0 0' | $SUDO tee -a /etc/fstab >/dev/null
fi

echo "[BTCPERP.OS] Installing Docker if missing..."
if ! command -v docker >/dev/null 2>&1; then
  curl -fsSL https://get.docker.com | $SUDO sh
fi

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

if [ ! -f ".env" ]; then
  cp .env.example .env
  echo "[BTCPERP.OS] Created .env from .env.example — fill in GOOGLE_SHEETS_WEBHOOK_URL if you want phone Sheets sync."
fi

mkdir -p data/cache
$SUDO docker compose -f deploy/docker-compose.yml up -d --build

# Open port 3001 in Ubuntu iptables (needed on Oracle Cloud Ubuntu images)
if command -v iptables >/dev/null 2>&1; then
  $SUDO iptables -C INPUT -p tcp --dport 3001 -j ACCEPT 2>/dev/null || \
    $SUDO iptables -I INPUT 6 -m state --state NEW -p tcp --dport 3001 -j ACCEPT || true
  if command -v netfilter-persistent >/dev/null 2>&1; then
    $SUDO netfilter-persistent save || true
  fi
fi

echo "[BTCPERP.OS] Running 24/7! Engine cron fires at 00:05, 04:05, 08:05, 12:05, 16:05, 20:05 UTC."
echo "[BTCPERP.OS] Dashboard: http://<your-vps-ip>:3001"
echo "[BTCPERP.OS] Logs: sudo docker logs -f btcperp-engine"
