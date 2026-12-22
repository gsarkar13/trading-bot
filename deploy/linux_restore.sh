#!/usr/bin/env bash
# Restore the trading database from an essentials backup (D161), e.g. on a NEW server
# after `sudo bash deploy/linux_setup.sh`:
#     sudo bash deploy/linux_restore.sh /home/ubuntu/platform-essentials-2026-12-22.db.gz
# Make sure the OLD server's engine is stopped first: two hosts must never trade one
# account (RUNBOOK section 8). The backup is checked before anything changes; the current
# database is kept as data/platform.db.before-restore-<time>. Next steps are printed.
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
USER_NAME=algo
if [ "$#" -ne 1 ]; then
  echo "usage: sudo bash deploy/linux_restore.sh <platform-essentials-YYYY-MM-DD.db.gz>"
  exit 2
fi
NOW=$(TZ=Asia/Kolkata date +%H%M)
DOW=$(TZ=Asia/Kolkata date +%u)
if [ "$DOW" -le 5 ] && [ "$NOW" -ge 0830 ] && [ "$NOW" -le 1545 ]; then
  echo "Trading hours (08:30-15:45 IST): not restoring now. Run after 15:45."
  exit 1
fi
if systemctl is-active --quiet algo-engine.service; then
  echo "The engine is running: stop it first (sudo systemctl stop algo-engine)."
  exit 1
fi
SRC="$(readlink -f "$1")"
if [ ! -f "$SRC" ]; then
  echo "Not found: $1"
  exit 1
fi
cd "$REPO"
as_algo() { sudo -u "$USER_NAME" -H "$@"; }
IN="data/restore-in.$(basename "$SRC")"
install -o "$USER_NAME" -g "$USER_NAME" -m 600 "$SRC" "$IN"
trap 'rm -f "$REPO/$IN"' EXIT
as_algo .venv/bin/python -m app.tools.restore_db "$IN"
as_algo .venv/bin/python -m app.tools.init_db
cat <<'NEXT'

Database restored. Next, in this order (RUNBOOK section 7):
  1. Keys (from your password manager):  sudo algo-tool configure_host
                                          sudo algo-tool configure_host --flattrade
  2. Broker logins: sudo algo-tool autologin setup flattrade   (and fyers if used)
  3. A NEW server has a NEW public IP: register it with Flattrade (and Fyers) and put it
     in config/host.yaml as registered_static_ip, before any real order.
  4. Market history: sudo algo-tool backfill --from <date>   (candles are not in backups)
  5. Real money again: sudo algo-tool golive   (then --enable after 15:45)
NEXT
