#!/usr/bin/env bash
# One-time server setup (Ubuntu 24.04 LTS on AWS Lightsail, Mumbai). Run as root:
#   sudo bash deploy/linux_setup.sh
# from inside the cloned repository. Safe to run again (idempotent).
# What it does: timezone + NTP, 1 GB swap (P6), Python 3.12 venv, the `algo` service
# user, database, systemd units and timers, the `algo-unlock` command, the restart alert,
# and no automatic restarts after updates (D82). It does NOT open
# any port: the dashboard stays on 127.0.0.1 (use Tailscale, see docs/RUNBOOK.md).
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a  # no pop-up questions from apt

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
for t in algo-unlock algo-tool; do
  sed -e "s#@REPO@#$REPO#g" "$REPO/deploy/linux/$t.sh" > "/usr/local/bin/$t"
  chmod 0755 "/usr/local/bin/$t"
done
systemctl daemon-reload
systemctl enable --now algo-engine.timer >/dev/null
# per-second archive housekeeping after the close (D116; the recording runs in the engine)
systemctl enable --now algo-archive.timer >/dev/null
# next week's NIFTY option candles from Flattrade after the close (D154)
systemctl enable --now algo-nextweek.timer >/dev/null
# daily Fyers expired-contract gap fill after the close (D169, D178)
systemctl enable --now algo-fyers-fill.timer >/dev/null
# daily automatic code update check outside market hours (D184)
systemctl enable --now algo-update.timer >/dev/null
# the watchdog waits for `algo-unlock` (its unit needs /run/algo/vault.env)
systemctl enable algo-watchdog.service >/dev/null
systemctl enable --now algo-lab.service >/dev/null  # always on (Backtest Lab, port 8601)
# restart alert (D82): needs no vault, so it can say "the vault is locked"
systemctl enable algo-boot-alert.service >/dev/null
# unlocks by itself after a restart only if the trader ran `sudo algo-unlock --remember`
systemctl enable algo-autounlock.service >/dev/null
systemctl enable --now algo-locked-check.timer >/dev/null
# daily broker logins without manual input (D84): does nothing until credentials are
# stored with `sudo algo-tool autologin setup fyers|flattrade`
systemctl enable --now algo-autologin.timer >/dev/null

echo "== no surprise restarts (D82)"
# Security updates still install every day, but the server is never restarted by them:
# a restart locks the vault (nothing trades until `sudo algo-unlock`). The watchdog says
# on Telegram, after the close, when a restart is needed; restart at a weekend.
cat > /etc/apt/apt.conf.d/52algo-no-auto-reboot <<'APT'
// algo trading server (docs/DECISIONS.md D82): never restart by itself after updates
Unattended-Upgrade::Automatic-Reboot "false";
APT
# ... and an update never restarts the trading services mid-session (needrestart would)
if [ -d /etc/needrestart ]; then
  mkdir -p /etc/needrestart/conf.d
  cat > /etc/needrestart/conf.d/algo.conf <<'NR'
# algo trading server (D82): never restart the algo-* services after a library update
$nrconf{override_rc}{qr(^algo-)} = 0;
NR
fi

echo "== IPv4 first (D98)"
# Brokers accept orders/logins only from the registered static IPv4. This server may also
# have IPv6, and broker hosts behind Cloudflare answer IPv6 first, so prefer IPv4 for
# every program (the Flattrade code also forces IPv4 itself).
grep -q '^precedence ::ffff:0:0/96' /etc/gai.conf 2>/dev/null \
  || echo 'precedence ::ffff:0:0/96  100   # algo (D98): prefer IPv4, the broker-registered IP' >> /etc/gai.conf

echo
echo "Done. Next (docs/RUNBOOK.md 1.4): the guided settings, where you type your keys:"
echo "  sudo bash $REPO/deploy/linux_configure.sh"
echo "The engine then starts by itself at 08:50 IST on weekdays."
