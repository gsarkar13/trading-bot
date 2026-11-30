#!/usr/bin/env bash
# Give the services the vault passphrase after a boot: sudo algo-unlock
# It is kept ONLY in RAM (/run is a tmpfs, wiped at every reboot), readable only by the
# service user. Nothing is written to disk. Until this runs, nothing can log in or trade.
set -euo pipefail
USER_NAME=algo
read -r -s -p "Vault passphrase: " P; echo
[ ${#P} -ge 8 ] || { echo "too short"; exit 1; }
install -d -m 0700 -o "$USER_NAME" -g "$USER_NAME" /run/algo
umask 077
printf 'ALGO_VAULT_PASSPHRASE=%s\n' "$P" > /run/algo/vault.env
chown "$USER_NAME:$USER_NAME" /run/algo/vault.env
unset P
systemctl restart algo-watchdog.service || true
echo "Unlocked until the next reboot."
