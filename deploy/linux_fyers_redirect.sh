#!/usr/bin/env bash
# One-tap Fyers login (D87): give the always-on service (port 8601) an https address on
# YOUR tailnet, so Fyers can send your phone back to the server after the daily login.
#   sudo bash deploy/linux_fyers_redirect.sh
# Needs, once, in the Tailscale admin console (login.tailscale.com -> DNS): MagicDNS ON and
# "HTTPS Certificates" enabled. Only your own Tailscale devices can reach the address.
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "run it with sudo"; exit 1; }
command -v tailscale >/dev/null || { echo "Tailscale is not installed"; exit 1; }
if ! tailscale serve --bg 8601; then
  echo
  echo "Tailscale refused. In the admin console (login.tailscale.com -> DNS) turn on"
  echo "MagicDNS and 'HTTPS Certificates', then run this again."
  exit 1
fi
NAME=$(tailscale status --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))')
URL="https://$NAME/fyers/callback"
echo
echo "Done. Your Fyers redirect address is:"
echo
echo "    $URL"
echo
echo "1) fyers.in/web/api-dashboard/user-apps -> My apps -> your app -> Redirect URL: paste it, save."
echo "2) sudo algo-tool configure_host   (Enter everywhere, except 'Fyers Redirect URL': paste it)"
echo "3) sudo systemctl restart algo-watchdog algo-lab"
echo "Then, with Tailscale ON on your phone, tap the login link from the bot: after the"
echo "Fyers login the page says 'Logged in'. If the page times out, turn Tailscale on;"
echo "you can also paste the address it was stuck on to the bot, which finishes the login."
