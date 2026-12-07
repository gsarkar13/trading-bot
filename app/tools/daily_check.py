"""Daily check: paper vs backtest on one day's candles (runs by itself after the close).

    python -m app.tools.daily_check                    (today)
    python -m app.tools.daily_check --date 2026-12-08  (any stored day)
    python -m app.tools.daily_check --send             (also send the summary to Telegram)

Writes reports/daily_check/<date>.json and prints the summary.
"""

from __future__ import annotations

import argparse
import datetime as dt
import sys

from app.config.loader import REPO_ROOT, load_config
from app.core.timeutil import IST


def main(argv: list[str] | None = None) -> int:
    from app.core.logsetup import setup_logging
    from app.db.session import make_engine
    from app.engine.alerts import AlertBus
    from app.research.daily_check import message, run_daily_check, write

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--date", type=dt.date.fromisoformat)
    ap.add_argument("--send", action="store_true", help="also send the summary to Telegram")
    a = ap.parse_args(argv)
    setup_logging(None)
    cfg = load_config()
    day = a.date or dt.datetime.now(IST).date()
    db = make_engine(cfg.database.url, cfg.database.sqlite_busy_timeout_ms)
    s = run_daily_check(db, cfg, day)
    p = write(s, REPO_ROOT / "reports" / "daily_check")
    level, text = message(s)
    print(text)
    print(f"(saved {p})")
    if a.send:
        AlertBus(db, cfg.instance.instance_id, lambda: dt.datetime.now(dt.UTC)).emit(
            level, "CHECK", text, {"day": s["day"]}
        )
    return 0 if level == "info" else 1


if __name__ == "__main__":
    sys.exit(main())
