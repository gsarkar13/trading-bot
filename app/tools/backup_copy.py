"""Dated off-server copies of the trading database's essentials (D161).

    python -m app.tools.backup_copy                 (the laptop's nightly job runs it)
    python -m app.tools.backup_copy --to "C:\\Users\\me\\OneDrive\\AlgoBackups"

Reads data/platform.db (on the laptop: the server's newest nightly backup, just synced)
and writes platform-essentials-<date>.db.gz into the backup folder, keeping the newest 14.
The folder: --to, else ALGO_BACKUP_DIR from the environment or .env, else ~/AlgoBackups.
Point it at a folder OneDrive or Google Drive syncs for a second off-site copy. No
secrets are ever in it. Restore: deploy/linux_restore.sh (RUNBOOK section 7).
"""

from __future__ import annotations

import argparse
import datetime as dt
import os
import sys
from pathlib import Path

from app.research import backup as bk


def backup_dir(arg: str | None, env_file: Path = Path(".env")) -> Path:
    if arg:
        return Path(arg).expanduser()
    v = os.environ.get("ALGO_BACKUP_DIR")
    if not v and env_file.exists():
        for ln in env_file.read_text(encoding="utf-8").splitlines():
            if ln.strip().startswith("ALGO_BACKUP_DIR="):
                v = ln.split("=", 1)[1].strip().strip('"')
    return Path(v).expanduser() if v else Path.home() / "AlgoBackups"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="backup_copy", description=__doc__)
    ap.add_argument("--to", default=None, help="backup folder")
    ap.add_argument("--src", default="data/platform.db")
    ap.add_argument("--keep", type=int, default=bk.KEEP)
    a = ap.parse_args(argv)
    src = Path(a.src)
    if not src.exists():
        print(f"No {src}: nothing to back up (run the sync first).")
        return 1
    dest = backup_dir(a.to)
    from app.core.timeutil import IST

    m = bk.essentials(src, dest, dt.datetime.now(IST).date(), a.keep)
    rows = m["rows"]
    print(
        f"Backup: {m['file']} ({m['backup_bytes'] / 1e6:.1f} MB; trades "
        f"{rows.get('trades', 0)}, strategies {rows.get('strategies', 0)}); kept the newest "
        f"{a.keep}" + (f", removed {len(m['removed'])} older" if m["removed"] else "")
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
