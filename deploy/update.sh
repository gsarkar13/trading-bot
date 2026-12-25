#!/usr/bin/env bash
# Update to the latest merged code. Run as root on the server, OUTSIDE market hours and
# with the engine stopped:   sudo bash deploy/update.sh
# Order: pull -> install -> TESTS -> (only if they pass) migrate the database and refresh
# the units. If the tests fail, the previous code is put back and nothing else changes.
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
USER_NAME=algo
NOW=$(TZ=Asia/Kolkata date +%H%M)
DOW=$(TZ=Asia/Kolkata date +%u)
TODAY=$(TZ=Asia/Kolkata date +%F)
# an NSE trading holiday in config/calendar/nse_<year>.yaml (its `holidays:` list only)
nse_holiday() {
  local cal="$REPO/config/calendar/nse_${1:0:4}.yaml"
  [ -f "$cal" ] && sed -n '/^holidays:/,/^[a-z_]\+:/p' "$cal" | grep -Eq "date: *\"?$1\"?"
}
if [ "$DOW" -le 5 ] && [ "$NOW" -ge 0830 ] && [ "$NOW" -le 1545 ] && ! nse_holiday "$TODAY"; then
  echo "Trading hours (08:30-15:45 IST): not updating now. Run after 15:45."
  exit 1
fi
if systemctl is-active --quiet algo-engine.service; then
  echo "The engine is running: stop it first (sudo systemctl stop algo-engine)."
  exit 1
fi
cd "$REPO"
as_algo() { sudo -u "$USER_NAME" -H "$@"; }
OLD=$(as_algo git rev-parse HEAD)
as_algo git pull --ff-only
as_algo .venv/bin/pip install -q -e ".[dev]"
if ! as_algo .venv/bin/python -m pytest -q -x; then
  echo "Tests FAILED: going back to $OLD. Nothing was migrated."
  as_algo git reset -q --hard "$OLD"
  as_algo .venv/bin/pip install -q -e ".[dev]"
  exit 1
fi
as_algo .venv/bin/python -m app.tools.init_db
bash deploy/linux_setup.sh >/dev/null  # refresh units if they changed
systemctl restart algo-watchdog.service || true
systemctl restart algo-lab.service || true
echo "Updated to $(as_algo git rev-parse --short HEAD). The engine starts at 08:50 IST on weekdays."
