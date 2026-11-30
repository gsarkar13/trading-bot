#!/usr/bin/env bash
# Update to the latest merged code. Run as root on the server, OUTSIDE market hours:
#   sudo bash deploy/update.sh
# Pulls, installs packages, migrates the database, runs the tests, restarts the services.
# Stops (and restarts nothing) if any step fails.
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
USER_NAME=algo
NOW=$(TZ=Asia/Kolkata date +%H%M)
DOW=$(TZ=Asia/Kolkata date +%u)
if [ "$DOW" -le 5 ] && [ "$NOW" -ge 0900 ] && [ "$NOW" -le 1540 ]; then
  echo "Market hours: not updating now (positions may be open). Run after 15:40 IST."
  exit 1
fi
cd "$REPO"
sudo -u "$USER_NAME" git pull --ff-only
sudo -u "$USER_NAME" .venv/bin/pip install -q -e ".[dev]"
sudo -u "$USER_NAME" .venv/bin/python -m app.tools.init_db
sudo -u "$USER_NAME" .venv/bin/python -m pytest -q -x
bash deploy/linux_setup.sh >/dev/null  # refresh units if they changed
systemctl restart algo-watchdog.service
echo "Updated. The engine starts at its next timer (08:50 IST on weekdays)."
