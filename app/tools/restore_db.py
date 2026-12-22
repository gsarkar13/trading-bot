"""Restore the trading database from an essentials backup (D161).

    python -m app.tools.restore_db <platform-essentials-YYYY-MM-DD.db.gz>

On the server use deploy/linux_restore.sh (it stops at market hours and when the engine
runs, then calls this and init_db). The backup is checked before anything changes; the
current data/platform.db, if any, is kept beside it as platform.db.before-restore-<time>.
Market data (candles) is not in the backup: download it again with `algo-tool backfill`.
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

from app.research import backup as bk

DB = Path("data") / "platform.db"


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print(__doc__)
        return 2
    src = Path(args[0])
    if not src.exists():
        print(f"Not found: {src}")
        return 1
    try:
        kept = bk.restore(src, DB)
    except RuntimeError as e:
        print(f"Refused: {e}")
        return 1
    db = sqlite3.connect(DB)
    try:
        n = {
            "trades": db.execute("SELECT count(*) FROM trades").fetchone()[0],
            "strategies": db.execute("SELECT count(*) FROM strategies").fetchone()[0],
        }
    finally:
        db.close()
    print(f"Restored {DB} from {src.name}: {n['trades']} trades, {n['strategies']} strategies.")
    if kept is not None:
        print(f"The previous database is kept as {kept}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
