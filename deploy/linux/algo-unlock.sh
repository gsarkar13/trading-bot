#!/usr/bin/env bash
# Give the services the vault passphrase after a boot: sudo algo-unlock
# Kept ONLY in RAM: a small tmpfs at /run/algo mounted with `noswap` (Linux 6.4+), so
# it is never written to disk or swap; readable only by the service user. Honest limit:
# the running Python processes also hold it in their memory, which the kernel could
# swap out under memory pressure. Until this runs, nothing can log in or trade.
set -euo pipefail
USER_NAME=algo
VAULT=@REPO@/data/vault.json
read -r -s -p "Vault passphrase: " P; echo
[ ${#P} -ge 8 ] || { echo "too short (at least 8 characters)"; exit 1; }
if [ ! -e "$VAULT" ]; then
  # first time: no vault yet, so a typo would silently become the passphrase
  read -r -s -p "First time: type it again: " P2; echo
  [ "$P" = "$P2" ] || { echo "The two entries differ. Nothing saved."; exit 1; }
  unset P2
  echo "Remember it: you type it after every server restart. It is not stored on disk."
fi
install -d -m 0700 -o "$USER_NAME" -g "$USER_NAME" /run/algo
if ! mountpoint -q /run/algo; then
  mount -t tmpfs -o size=1m,mode=0700,noswap tmpfs /run/algo 2>/dev/null \
    || mount -t tmpfs -o size=1m,mode=0700 tmpfs /run/algo
  chown "$USER_NAME:$USER_NAME" /run/algo
fi
umask 077
# systemd EnvironmentFile: double-quoted value, backslash and quote escaped
ESC=${P//\\/\\\\}; ESC=${ESC//\"/\\\"}
printf 'ALGO_VAULT_PASSPHRASE="%s"\n' "$ESC" > /run/algo/vault.env
chown "$USER_NAME:$USER_NAME" /run/algo/vault.env
unset P ESC
systemctl restart algo-watchdog.service || true
# after a reboot during the trading day the 08:50 timer has already passed: start now
NOW=$(TZ=Asia/Kolkata date +%H%M); DOW=$(TZ=Asia/Kolkata date +%u)
if [ "$DOW" -le 5 ] && [ "$NOW" -ge 0800 ] && [ "$NOW" -lt 1530 ]; then
  systemctl start algo-engine.service && echo "Engine started."
fi
echo "Unlocked until the next reboot."
