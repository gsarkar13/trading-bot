"""Download as much past 1-minute history from Flattrade as it gives (D105).

    sudo algo-tool backfill_flattrade                # back from yesterday until it runs out
    sudo algo-tool backfill_flattrade --from 2026-01-01 --to 2026-12-08

NIFTY, BANKNIFTY and India VIX, one day per request (TPSeries), filed as
`flattrade_hist` next to Fyers' `fyers_hist`, so both brokers' data can be backtested and
compared (`algo-tool lab_compare`). Futures are not downloaded: Flattrade lists only live
contracts, so past front-month futures are not available from it.
* Walks back day by day and stops after 7 weekdays in a row without NIFTY data (the end
  of what Flattrade keeps; holidays are never that long), or at --from.
* Days already stored (>= 370 minutes) are skipped, so it can be re-run.
* Needs today's Flattrade login (07:00 automatic). Refuses 09:00-15:45 IST on weekdays
  unless --force, so it never competes with the trading engine for requests.
Writes reports/backfill/flattrade_<from>_<to>.json.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from sqlalchemy import Engine

from app.core.timeutil import IST, in_session, to_ist
from app.data.bars import Bar
from app.data.store import load_bars, upsert_bars

SERIES = (
    ("INDEX|NIFTY", "NSE:NIFTY50-INDEX"),
    ("INDEX|BANKNIFTY", "NSE:NIFTYBANK-INDEX"),
    ("INDEX|INDIAVIX", "NSE:INDIAVIX-INDEX"),
)
SOURCE = "flattrade_hist"
FULL_DAY = 370
STOP_AFTER_EMPTY = 7

History = Callable[[str, str, dt.date, dt.date], list[Bar]]


def stored_minutes(engine: Engine, key: str, day: dt.date) -> int:
    return sum(
        1
        for b in load_bars(engine, key, "1m", SOURCE, day, day)
        if to_ist(b.ts).date() == day and in_session(b.ts)
    )


def backfill(
    engine: Engine,
    history: History,
    start: dt.date | None,
    end: dt.date,
    log: Callable[[str], None] = print,
) -> dict[str, Any]:
    """Newest day first. Returns per-day counts and where the history ended."""
    from app.data.resample import daily

    out: dict[str, Any] = {"days": {}, "empty_weekdays": [], "errors": {}}
    empty_run = 0
    d = end
    while start is None or d >= start:
        if d.weekday() >= 5:
            d -= dt.timedelta(days=1)
            continue
        got: dict[str, int] = {}
        for key, sym in SERIES:
            if stored_minutes(engine, key, d) >= FULL_DAY:
                got[key] = -1  # already stored
                continue
            try:
                bars = [b for b in history(sym, "1", d, d) if to_ist(b.ts).date() == d]
            except Exception as e:  # keep going: one failed request is not the end
                out["errors"][f"{d} {key}"] = f"{type(e).__name__}: {e}"[:160]
                got[key] = 0
                if "expired" in str(e).lower() or "AuthExpired" in type(e).__name__:
                    log("Flattrade session expired: log in again and re-run")
                    out["stopped"] = "session expired"
                    return out
                continue
            if bars:
                upsert_bars(engine, key, "1m", SOURCE, bars)
                upsert_bars(engine, key, "1d", SOURCE, daily(bars))
            got[key] = len(bars)
        out["days"][d.isoformat()] = got
        if got.get("INDEX|NIFTY", 0) == 0:
            empty_run += 1
            out["empty_weekdays"].append(d.isoformat())
            if empty_run >= STOP_AFTER_EMPTY and start is None:
                out["stopped"] = f"no data for {STOP_AFTER_EMPTY} weekdays in a row"
                break
        else:
            empty_run = 0
            log(
                f"{d}  "
                + "  ".join(f"{k.split('|')[1]} {v if v >= 0 else 'had'}" for k, v in got.items())
            )
        d -= dt.timedelta(days=1)
    with_data = [k for k, v in out["days"].items() if v.get("INDEX|NIFTY", 0) != 0]
    out["first_day"] = min(with_data) if with_data else None
    out["last_day"] = max(with_data) if with_data else None
    out["days_with_data"] = len(with_data)
    return out


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - needs a Flattrade login
    from app.adapters.fyers.session import open_vault
    from app.adapters.fyers.symbols import SymbolMap, download_master, parse_master
    from app.config.loader import load_config
    from app.config.secrets import Secrets
    from app.db.session import make_engine
    from app.services.data_feed import _flattrade

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--from", dest="start", type=dt.date.fromisoformat, default=None)
    ap.add_argument("--to", dest="end", type=dt.date.fromisoformat, default=None)
    ap.add_argument("--force", action="store_true", help="allow running in market hours")
    a = ap.parse_args(argv)
    now = dt.datetime.now(IST)
    if now.weekday() < 5 and dt.time(9, 0) <= now.time() <= dt.time(15, 45) and not a.force:
        print("Market hours: run after 15:45 (or add --force).")
        return 1
    end = a.end or (now.date() - dt.timedelta(days=1))
    cfg = load_config()
    smap = SymbolMap(parse_master(download_master("NSE_FO") + download_master("NSE_CM")))
    feed = _flattrade(cfg, open_vault(Secrets()), smap, lambda: dt.datetime.now(dt.UTC), None)
    engine = make_engine(cfg.database.url, cfg.database.sqlite_busy_timeout_ms)
    print(f"Downloading Flattrade 1-minute history back from {end} ...")
    r = backfill(engine, feed.client.history, a.start, end)
    out = Path("reports") / "backfill"
    out.mkdir(parents=True, exist_ok=True)
    f = out / f"flattrade_{r.get('first_day')}_{r.get('last_day')}.json"
    f.write_text(json.dumps(r, indent=1), encoding="utf-8")
    print(
        f"\nFlattrade history: {r['days_with_data']} days with data, "
        f"{r.get('first_day')} .. {r.get('last_day')}"
        + (f" (stopped: {r['stopped']})" if r.get("stopped") else "")
        + (f"; {len(r['errors'])} failed requests" if r["errors"] else "")
        + f"\nReport: {f}"
        + "\nNext: sudo algo-tool lab_compare"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
