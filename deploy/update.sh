#!/usr/bin/env bash
# Update to the latest merged code. Run as root on the server, OUTSIDE market hours and
# with the engine stopped:   sudo bash deploy/update.sh [--auto]
# Order: pull -> install -> TESTS -> (only if they pass) migrate the database and refresh
# the units. If the tests fail, the previous code is put back and nothing else changes.
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
USER_NAME=algo
# an NSE trading holiday in config/calendar/nse_<year>.yaml (its `holidays:` list only)
nse_holiday() {
  local cal="$REPO/config/calendar/nse_${1:0:4}.yaml"
  [ -f "$cal" ] && sed -n '/^holidays:/,/^[a-z_]\+:/p' "$cal" | grep -Eq "date: *\"?$1\"?"
}
as_algo() { sudo -u "$USER_NAME" -H "$@"; }

main() {
  local auto=0
  if [ "${1:-}" = "--auto" ]; then
    auto=1
  elif [ "$#" -gt 0 ]; then
    echo "Usage: sudo bash deploy/update.sh [--auto]" >&2
    exit 2
  fi
  local lock_file="/run/algo-update.lock"
  [ -w "$(dirname "$lock_file")" ] || lock_file="/tmp/algo-update.lock"
  exec 9>"$lock_file"
  if command -v flock >/dev/null 2>&1 && ! flock -n 9; then
    echo "Another update.sh run is already in progress."
    [ "$auto" -eq 1 ] && exit 0 || exit 1
  fi
  local now dow today
  now=$(TZ=Asia/Kolkata date +%H%M)
  dow=$(TZ=Asia/Kolkata date +%u)
  today=$(TZ=Asia/Kolkata date +%F)
  if [ "$dow" -le 5 ] && [ "$now" -ge 0830 ] && [ "$now" -le 1545 ] && ! nse_holiday "$today"; then
    echo "Trading hours (08:30-15:45 IST): not updating now. Run after 15:45."
    [ "$auto" -eq 1 ] && exit 0 || exit 1
  fi
  if systemctl is-active --quiet algo-engine.service 2>/dev/null; then
    echo "The engine is running: stop it first (sudo systemctl stop algo-engine)."
    [ "$auto" -eq 1 ] && exit 0 || exit 1
  fi
  cd "$REPO"
  local old upstream
  if [ "$auto" -eq 1 ]; then
    as_algo git fetch --quiet
    old=$(as_algo git rev-parse HEAD)
    upstream=$(as_algo git rev-parse '@{u}')
    if [ "$old" = "$upstream" ]; then
      echo "Already up to date ($(as_algo git rev-parse --short HEAD))."
      exit 0
    fi
  else
    old=$(as_algo git rev-parse HEAD)
  fi
  as_algo git pull --ff-only
  as_algo .venv/bin/pip install -q -e ".[dev]"
  if ! as_algo .venv/bin/python -m pytest -q -x; then
    echo "Tests FAILED: going back to $old. Nothing was migrated."
    as_algo git reset -q --hard "$old"
    as_algo .venv/bin/pip install -q -e ".[dev]"
    exit 1
  fi
  as_algo .venv/bin/python -m app.tools.init_db
  bash deploy/linux_setup.sh >/dev/null  # refresh units if they changed
  systemctl restart algo-watchdog.service || true
  systemctl restart algo-lab.service || true
  echo "Updated to $(as_algo git rev-parse --short HEAD). The engine starts at 08:50 IST on weekdays."
}

main "$@"
