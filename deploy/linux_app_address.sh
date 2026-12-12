#!/usr/bin/env bash
# One app address for phone and laptop (D120): prints the https address of the always-on
# service on YOUR tailnet (the same `tailscale serve` as the one-tap Fyers login, D87).
#   sudo bash deploy/linux_app_address.sh
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "run it with sudo"; exit 1; }
command -v tailscale >/dev/null || { echo "Tailscale is not installed"; exit 1; }
if ! tailscale serve status 2>/dev/null | grep -q "8601"; then
  if ! tailscale serve --bg 8601; then
    echo "Tailscale refused. In login.tailscale.com -> DNS turn on MagicDNS and"
    echo "'HTTPS Certificates', then run this again."
    exit 1
  fi
fi
NAME=$(tailscale status --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))')
echo
echo "Your app address (only your own Tailscale devices can open it):"
echo
echo "    https://$NAME"
echo
echo "Phone (Android, Chrome): open it, log in, menu (three dots) -> 'Install app'."
echo "Laptop (Windows, Chrome or Edge): open it, log in, install icon in the address bar."
echo "Live while the engine runs (08:50-15:40 on trading days); history, Lab and journal"
echo "at any time. Updates arrive by themselves after each server update."
