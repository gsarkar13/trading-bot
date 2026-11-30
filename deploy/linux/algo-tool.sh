#!/usr/bin/env bash
# Run one of the platform's tools as the service user, from the code folder:
#   sudo algo-tool login            (Fyers login by hand, if Telegram isn't set up)
#   sudo algo-tool flatten --confirm FLATTEN
#   sudo algo-tool configure_host --check
# Installed by deploy/linux_setup.sh (@REPO@ is filled in there).
set -euo pipefail
REPO=@REPO@
T=${1:-}
if ! [[ "$T" =~ ^[a-z_]+$ ]] || [ ! -f "$REPO/app/tools/$T.py" ]; then
  echo "usage: sudo algo-tool <tool> [args]   tools: $(cd "$REPO/app/tools" && ls ./*.py | sed 's#./##; s#\.py##' | grep -v '^__' | tr '\n' ' ')"
  exit 2
fi
shift
cd /
exec sudo -u algo -H env -C "$REPO" "$REPO/.venv/bin/python" -m "app.tools.$T" "$@"
