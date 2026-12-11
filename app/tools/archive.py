"""Per-second market archive (D115, D116; recorded inside the engine): housekeeping.

sudo algo-tool archive status           size, days stored, paused or not
sudo algo-tool archive export-raw       copy the database's raw ticks to the archive
sudo algo-tool archive finalize --date 2026-12-11   join a day left unfinished
sudo algo-tool archive show --date 2026-12-11 [--key INDEX|NIFTY]
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path

from app.core.timeutil import IST


def _root() -> Path:
    from app.config.loader import load_config

    return Path(load_config().archive.dir)


def status() -> int:
    from app.research.tickarchive import archive_bytes, stored_days
    from app.services.archive import PAUSE_FILE

    root = _root()
    days = stored_days(root)
    sec = [d for d, k, _p in days if k == "sec"]
    raw = [d for d, k, _p in days if k == "raw"]
    print(f"Archive {root}: {archive_bytes(root) / 1e6:.1f} MB")
    print(f"  per-second days: {len(sec)}" + (f" ({sec[0]} .. {sec[-1]})" if sec else ""))
    print(f"  raw-tick days:   {len(raw)}" + (f" ({raw[0]} .. {raw[-1]})" if raw else ""))
    pause = root / PAUSE_FILE
    print(f"  paused:          {pause.read_text('utf-8').strip() if pause.exists() else 'no'}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="algo-tool archive")
    ap.add_argument("cmd", choices=["status", "export-raw", "finalize", "show"])
    ap.add_argument("--date", type=dt.date.fromisoformat)
    ap.add_argument("--key")
    a = ap.parse_args(argv)
    if a.cmd == "status":
        return status()
    root = _root()
    if a.cmd == "finalize":
        from app.services.archive import finalize_day

        info = finalize_day(root, a.date or dt.datetime.now(IST).date())
        print(json.dumps(info, default=str))
        return 0
    if a.cmd == "export-raw":
        from app.config.loader import load_config
        from app.db.session import make_engine
        from app.services.archive import export_missing_raw, export_raw_ticks

        cfg = load_config()
        db = make_engine(cfg.database.url, cfg.database.sqlite_busy_timeout_ms)
        done = (
            [export_raw_ticks(db, root, a.date)]
            if a.date
            else export_missing_raw(db, root, dt.datetime.now(IST).date())
        )
        for r in done:
            print(f"{r['day']}: {r.get('rows', 0)} ticks, {r.get('bytes', 0) / 1e6:.1f} MB")
        print(f"{len(done)} day(s) exported")
        return 0
    if a.cmd == "show":
        from app.research.tickarchive import read_day

        if a.date is None:
            print("--date is needed")
            return 2
        data = read_day(root, a.date, "sec", {a.key} if a.key else None)
        for k, rows in sorted(data.items()):
            print(f"{k}: {len(rows)} seconds")
            if a.key:
                for r in rows[:20]:
                    print("  ", r)
        return 0
    return 2


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
