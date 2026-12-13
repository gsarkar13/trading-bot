"""NIFTY index 1-minute candles before Fyers' window (D123), from a free public data set.

    sudo algo-tool nifty_import                  2021-2025 (matches the option history)
    sudo algo-tool nifty_import --years 2019 2020

Source: github.com/technovusin/nifty50-historical-data (MIT), pinned to the commit that
was checked on 2026-12-13. One CSV per year (Epoch, Timestamp, Open, High, Low, Close).
Each year is checked before it is stored: its closes must equal the NIFTY price recorded
minute by minute in the trusted option history (D117) on at least 99% of the shared
minutes (2023 here: 99.97%). Years the option history doesn't cover are stored only with
--unchecked. Stored as source "github_hist", the LAST choice: Fyers / Flattrade minutes
always win where both exist. No futures volume and no VIX minutes in this set.
Refuses to run 09:00-15:45 IST on weekdays.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import io
import sys
from typing import Any

from app.core.timeutil import IST, in_session
from app.data.bars import Bar

COMMIT = "30845caf6adfefe9a9b8407486bf58fdf45ff4c3"
RAW = f"https://raw.githubusercontent.com/technovusin/nifty50-historical-data/{COMMIT}/1min"
SOURCE = "github_hist"
MIN_MATCH = 0.99


def url(year: int) -> str:
    return f"{RAW}/{year}/NIFTY50_1min_{year}.csv"


def parse(text: str) -> list[Bar]:
    out = []
    for r in csv.DictReader(io.StringIO(text)):
        try:
            ts = dt.datetime.fromtimestamp(int(r["Epoch"]), dt.UTC)
            o, h, lo, c = (float(r[k]) for k in ("Open", "High", "Low", "Close"))
        except (KeyError, ValueError):
            continue
        if not in_session(ts) or not (lo <= min(o, c) and h >= max(o, c)) or c <= 0:
            continue
        out.append(Bar(ts, o, h, lo, c, 0, None))
    return out


def check_against_options(bars: list[Bar], spot: dict[int, int]) -> dict[str, Any]:
    """Share of minutes whose close equals the option history's NIFTY price (+-0.05)."""
    both = same = 0
    bias = 0.0
    for b in bars:
        s = spot.get(int(b.ts.timestamp()))
        if s is None:
            continue
        both += 1
        d = b.close - s / 100
        same += abs(d) <= 0.05
        bias += d
    return {
        "shared": both,
        "match": round(same / both, 5) if both else None,
        "bias": round(bias / both, 3) if both else None,
    }


def option_spot(year: int) -> dict[int, int]:
    from app.research import dhan_options as dh

    if not dh.DB_PATH.exists():
        return {}
    db = dh.connect()
    a = dh.ist_epoch(dt.date(year, 1, 1), dt.time(0, 0))
    b = dh.ist_epoch(dt.date(year, 12, 31), dt.time(23, 59))
    try:
        return {
            int(ts): int(s)
            for ts, s in db.execute(
                "SELECT ts, max(spot) FROM bars WHERE ts BETWEEN ? AND ? AND spot IS NOT NULL "
                "GROUP BY ts",
                (a, b),
            )
        }
    finally:
        db.close()


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - network + server DB
    import httpx2 as httpx

    from app.config.loader import load_config
    from app.data.store import upsert_bars
    from app.db.session import make_engine

    ap = argparse.ArgumentParser(prog="algo-tool nifty_import")
    ap.add_argument("--years", nargs="*", type=int, default=list(range(2021, 2026)))
    ap.add_argument("--unchecked", action="store_true", help="store years the check can't cover")
    a = ap.parse_args(argv)
    now = dt.datetime.now(IST)
    if now.weekday() < 5 and dt.time(9, 0) <= now.time() <= dt.time(15, 45):
        print("Not during market hours (09:00-15:45 IST): run it after 15:45.")
        return 2
    cfg = load_config()
    eng = make_engine(cfg.database.url, cfg.database.sqlite_busy_timeout_ms)
    for y in a.years:
        if y < 2017 or y > 2025:
            print(f"{y}: not in the data set (2017-2025 as yearly files)")
            continue
        try:
            r = httpx.get(url(y), timeout=120.0, follow_redirects=True)
            r.raise_for_status()
        except httpx.HTTPError as e:
            print(f"{y}: download failed ({type(e).__name__}); try again later")
            return 1
        bars = parse(r.text)
        chk = check_against_options(bars, option_spot(y))
        days = len({b.ts.astimezone(IST).date() for b in bars})
        if chk["shared"] < 1000:
            if not a.unchecked:
                print(
                    f"{y}: {days} days, but the option history can't check it; skipped "
                    "(add --unchecked to store it anyway)"
                )
                continue
            verdict = "stored UNCHECKED"
        elif (chk["match"] or 0) < MIN_MATCH:
            print(
                f"{y}: only {100 * (chk['match'] or 0):.2f}% of {chk['shared']:,} minutes "
                "match the option history: NOT stored"
            )
            continue
        else:
            verdict = (
                f"{100 * chk['match']:.2f}% of {chk['shared']:,} minutes match, "
                f"bias {chk['bias']:+.2f} pt"
            )
        upsert_bars(eng, "INDEX|NIFTY", "1m", SOURCE, bars)
        print(f"{y}: {days} days, {len(bars):,} minutes; {verdict}", flush=True)
    print("\nDone. Backtests now use these minutes where Fyers/Flattrade have none.")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
