#!/usr/bin/env bash
# Give the services the vault passphrase.
#   sudo algo-unlock              ask; unlocked until the next restart
#   sudo algo-unlock --remember   ask, AND remember it on this server: after every restart
#                                 it unlocks by itself (D83, the trader's choice)
#   sudo algo-unlock --forget     delete the remembered passphrase (ask after restarts again)
#   algo-unlock --auto            (used at boot by algo-autounlock.service)
# While unlocked, the passphrase is kept in a small RAM-only folder (/run/algo, tmpfs with
# `noswap` on Linux 6.4+), readable only by the service user. Remembered, it is ALSO kept
# in /etc/algo/vault.pass (root only, mode 0400): then anyone with root on this server or
# a copy of its disk (a snapshot) can open the vault - that is the price of never typing it.
# Until the vault is unlocked, nothing can log in or trade.
set -euo pipefail
USER_NAME=algo
REPO=@REPO@
VAULT=$REPO/data/vault.json
SAVED_DIR=/etc/algo
SAVED=$SAVED_DIR/vault.pass
MODE=${1:-}
case "$MODE" in
  "" | --remember | --forget | --auto) ;;
  *) echo "usage: sudo algo-unlock [--remember | --forget]"; exit 2 ;;
esac
[ "$(id -u)" -eq 0 ] || { echo "run it with sudo"; exit 1; }

if [ "$MODE" = --forget ]; then
  rm -f "$SAVED"
  echo "Forgotten. After the next restart you unlock with: sudo algo-unlock"
  exit 0
fi

if [ "$MODE" = --auto ]; then
  [ -s "$SAVED" ] || { echo "no remembered passphrase: unlock with sudo algo-unlock"; exit 0; }
  P=$(cat "$SAVED")
else
  read -r -s -p "Vault passphrase: " P; echo
  [ ${#P} -ge 8 ] || { echo "too short (at least 8 characters)"; exit 1; }
  if [ ! -e "$VAULT" ]; then
    # first time: no vault yet, so a typo would silently become the passphrase
    read -r -s -p "First time: type it again: " P2; echo
    [ "$P" = "$P2" ] || { echo "The two entries differ. Nothing saved."; exit 1; }
    unset P2
  fi
fi

# a wrong passphrase must never be used, let alone remembered
if ! printf '%s' "$P" | sudo -u "$USER_NAME" -H env -C "$REPO" "$REPO/.venv/bin/python" \
    -m app.tools.vault_check; then
  echo "Wrong passphrase: nothing unlocked."
  exit 1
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
if [ "$MODE" = --remember ]; then
  install -d -m 0700 -o root -g root "$SAVED_DIR"
  printf '%s' "$P" > "$SAVED"
  chown root:root "$SAVED"
  chmod 0400 "$SAVED"
  echo "Remembered: after every restart the server unlocks by itself."
  echo "To stop that: sudo algo-unlock --forget"
fi
unset P ESC
# At boot (--auto) this runs INSIDE algo-autounlock.service, and the watchdog and the
# engine are ordered After= it. A waiting `systemctl restart/start` would wait for a job
# that waits for this script to end: a deadlock until TimeoutStartSec kills it and the
# unit shows "failed" although the vault is unlocked. So --auto only queues the jobs
# (--no-block); they run as soon as this unit is done.
NOBLOCK=()
[ "$MODE" = --auto ] && NOBLOCK=(--no-block)
systemctl restart "${NOBLOCK[@]}" algo-watchdog.service || true
# after a restart during the trading day the 08:50 timer has already passed: start now
NOW=$(TZ=Asia/Kolkata date +%H%M); DOW=$(TZ=Asia/Kolkata date +%u)
if [ "$DOW" -le 5 ] && [ "$NOW" -ge 0800 ] && [ "$NOW" -lt 1530 ]; then
  systemctl start "${NOBLOCK[@]}" algo-engine.service && echo "Engine started."
fi
echo "Unlocked."
