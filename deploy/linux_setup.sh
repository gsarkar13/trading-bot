#!/usr/bin/env bash
# One-time server setup (Ubuntu 24.04 LTS on AWS Lightsail, Mumbai). Run as root:
#   sudo bash deploy/linux_setup.sh
# from inside the cloned repository. Safe to run again (idempotent).
# What it does: timezone + NTP, 1 GB swap (P6), Python 3.12 venv, the `algo` service
# user, database, systemd units and timers, the `algo-unlock` command. It does NOT open
# any port: the dashboard stays on 127.0.0.1 (use Tailscale, see docs/RUNBOOK.md).
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
USER_NAME=algo

echo "== time: Asia/Kolkata + NTP"
timedatectl set-timezone Asia/Kolkata
apt-get update -qq
apt-get install -y -qq chrony python3.12 python3.12-venv git sqlite3 >/dev/null
systemctl enable --now chrony

echo "== 1 GB swap (only if none)"
if ! swapon --show | grep -q .; then
  fallocate -l 1G /swapfile && chmod 600 /swapfile && mkswap /swapfile >/dev/null
  swapon /swapfile && grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

echo "== service user and ownership"
id -u "$USER_NAME" >/dev/null 2>&1 || useradd --system --create-home --shell /usr/sbin/nologin "$USER_NAME"
chown -R "$USER_NAME:$USER_NAME" "$REPO"

echo "== Python environment"
sudo -u "$USER_NAME" bash -c "cd '$REPO' && { [ -x .venv/bin/python ] && .venv/bin/python -c 'import sys; sys.exit(sys.version_info[:2] != (3, 12))' || { rm -rf .venv; python3.12 -m venv .venv; }; } && .venv/bin/pip install -q --upgrade pip && .venv/bin/pip install -q -e . && .venv/bin/python -m app.tools.init_db"

echo "== systemd units"
for f in "$REPO"/deploy/linux/*.service "$REPO"/deploy/linux/*.timer; do
  sed -e "s#@REPO@#$REPO#g" -e "s#@USER@#$USER_NAME#g" "$f" > "/etc/systemd/system/$(basename "$f")"
done
install -m 0755 "$REPO/deploy/linux/algo-unlock.sh" /usr/local/bin/algo-unlock
systemctl daemon-reload
systemctl enable --now algo-engine.timer >/dev/null
# the watchdog waits for `algo-unlock` (its unit needs /run/algo/vault.env)
systemctl enable algo-watchdog.service >/dev/null

echo
echo "Done. Next (docs/RUNBOOK.md):"
echo "  1. put .env in $REPO (chmod 600, owner $USER_NAME); edit config/host.yaml"
echo "  2. sudo algo-unlock            # vault passphrase, kept in RAM only"
echo "  3. log in once: sudo -u $USER_NAME $REPO/.venv/bin/python -m app.tools.login"
echo "  4. the engine then starts by itself at 08:50 IST on weekdays"
