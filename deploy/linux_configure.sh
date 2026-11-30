#!/usr/bin/env bash
# Guided first-time settings on the server, after deploy/linux_setup.sh. Run:
#   sudo bash /home/algo/trading-bot/deploy/linux_configure.sh
# You type every key yourself. Nothing is printed back or sent anywhere. Safe to run
# again: Enter keeps each current value.
#   1. Fyers app keys, Telegram bot token, static IP  -> .env (owner-only), config/host.yaml
#   2. dashboard password (only a hash is stored)
#   3. Tailscale, so your phone can open the dashboard
#   4. vault passphrase (RAM only; again after every reboot: sudo algo-unlock)
#   5. Telegram: your chat id, so the bot obeys only you
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a
[ "$(id -u)" -eq 0 ] || { echo "Run it with sudo:  sudo bash $0"; exit 1; }
REPO="$(cd "$(dirname "$0")/.." && pwd)"
USER_NAME=algo
cd /
tool() { sudo -u "$USER_NAME" -H env -C "$REPO" "$REPO/.venv/bin/python" -m "app.tools.$1" "${@:2}"; }

echo; echo "== 1/5 Fyers app keys, Telegram bot token, static IP"
tool configure_host

echo; echo "== 2/5 Dashboard password"
if grep -q '^ALGO_DASHBOARD_PASSWORD_HASH=.' "$REPO/.env" 2>/dev/null; then
  echo "Already set. (To change it later: sudo algo-tool set_password)"
else
  until tool set_password; do echo "Let's try that again."; done
fi

echo; echo "== 3/5 Tailscale (phone -> dashboard)"
if ! command -v tailscale >/dev/null 2>&1; then
  curl -fsSL https://tailscale.com/install.sh | sh
fi
if ! tailscale ip -4 >/dev/null 2>&1; then
  echo "A link appears below. Open it on your phone or PC and log in to Tailscale"
  echo "with the SAME account you use in the Tailscale app on your phone."
  tailscale up
fi
TSIP=$(tailscale ip -4 | head -1)
tool configure_host --tailscale-ip "$TSIP"

echo; echo "== 4/5 Vault passphrase (protects your broker logins on this server)"
if [ -e /run/algo/vault.env ]; then
  echo "Already unlocked since the last restart."
else
  until algo-unlock; do echo "Let's try that again."; done
fi

echo; echo "== 5/5 Telegram"
if tool configure_host --needs-chat-id; then
  systemctl restart algo-watchdog.service
  echo "In Telegram, open your bot and send:  /start"
  echo "It replies 'Your chat id is <number>'."
  while true; do
    read -r -p "Type that number here: " CID
    if [[ "$CID" =~ ^-?[0-9]{3,20}$ ]]; then break; fi
    echo "Just the number, please."
  done
  tool configure_host --telegram-chat-id "$CID"
  systemctl restart algo-watchdog.service
  echo "Send /status to your bot: it should answer within a few seconds."
else
  echo "Nothing to do (no bot token, or the chat id is already set)."
  systemctl restart algo-watchdog.service || true
fi

echo; echo "== Summary"
tool configure_host --check
echo
echo "Dashboard (from your phone, with the Tailscale app on): http://$TSIP:8600"
echo "It answers only while the engine runs (weekdays from 08:50 IST)."
echo "Every trading day at 08:45 the bot sends a Fyers login link: log in, then paste"
echo "the address you land on back to the bot."
