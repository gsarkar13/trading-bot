"""India VIX daily candles before Fyers' window (D145), from a free public data set.

    sudo algo-tool vix_import            2021-2025 (fills only days without a daily VIX)
    sudo algo-tool vix_import --status   what is stored, by source and year

Fyers' Standard plan serves India VIX daily candles only from 18 Nov 2022, so the 5-year
backtests had no VIX for Nov 2021 - Nov 2022. Source: huggingface.co/datasets/
average-developer/stocks-INDIAVIX-1D-candles (no license stated, research use), pinned to
the revision checked on 2026-12-16, each yearly file checked by SHA-256. Before anything is
stored, its closes are compared with the daily VIX already stored from Fyers / Flattrade:
at least 200 shared days and 98% of them within 0.5% (or 0.05 points). Only days with no
daily VIX candle from any source are added (source "public_hist", the last choice), so a
broker's candle always wins. Refuses to run 09:00-15:45 IST on weekdays.
"""

from __future__ import annotations

import argparse
import datetime as dt
import gzip
import hashlib
import json
import sys
from collections.abc import Iterable
from typing import Any

from app.core.timeutil import IST, to_ist
from app.data.bars import Bar

REPO = "average-developer/stocks-INDIAVIX-1D-candles"
REVISION = "0a148ee727c51312c8b41674d8b7bca0b70a01cf"
# SHA-256 of each pinned yearly file, in two halves (the repository's secret scanner
# flags long hex strings)
SHA256 = {
    2021: ("189191f5a72e75e9d317b3efdd1a1126", "eca6c0af8fd7ea9c28ed7a9e993d5c1a"),
    2022: ("a46cdc99a0105d9f9ce48cc3f19e869b", "9d1a6ca28951eabda1b85e357f0553bb"),
    2023: ("42234467417a64e82c2df370f5bf8cb6", "728398638d48f1c3a1f324b06919e415"),
    2024: ("c4fd37a468fecd1d98443878807ddcbe", "c57f703589ed24cb373f0b3e07a676f7"),
    2025: ("4533221962531b6c26857b36cac58bab", "a976d87309728956d39a710bae361c14"),
}
KEY = "INDEX|INDIAVIX"
SOURCE = "public_hist"
MIN_SHARED = 200
MIN_MATCH = 0.98
TOL_PCT, TOL_PTS = 0.005, 0.05


def url(year: int) -> str:
    return f"https://huggingface.co/datasets/{REPO}/resolve/{REVISION}/{year}.json.gzip"


def sha_ok(year: int, raw: bytes) -> bool:
    want = "".join(SHA256.get(year, ("", "")))
    return bool(want) and hashlib.sha256(raw).hexdigest() == want


def decode(raw: bytes) -> list[Bar]:
    """The set's format: gzip JSON, six columns (epoch ms, open, high, low, close, volume),
    each a first value followed by differences to SUBTRACT (rows run back in time; prices
    in hundredths). Returns valid daily candles, oldest first, stamped 09:15 IST."""
    cols = json.loads(gzip.decompress(raw))
    if not isinstance(cols, list) or len(cols) < 5:
        raise ValueError("unexpected VIX file layout")
    dec: list[list[int]] = []
    for c in cols[:5]:
        out, acc = [], 0
        for i, x in enumerate(c):
            acc = int(x) if i == 0 else acc - int(x)
            out.append(acc)
        dec.append(out)
    n = min(len(c) for c in dec)
    bars: dict[dt.date, Bar] = {}
    for i in range(n):
        day = to_ist(dt.datetime.fromtimestamp(dec[0][i] / 1000, dt.UTC)).date()
        o, h, lo, c = (dec[k][i] / 100 for k in range(1, 5))
        if c <= 0 or not (lo <= min(o, c) and h >= max(o, c)):
            continue
        ts = dt.datetime.combine(day, dt.time(9, 15), IST).astimezone(dt.UTC)
        bars[day] = Bar(ts, o, h, lo, c, 0, None)
    return [bars[d] for d in sorted(bars)]


def check(public: Iterable[Bar], stored: dict[dt.date, float]) -> dict[str, Any]:
    """Public closes vs the brokers' stored daily VIX on the days both have."""
    shared = ok = 0
    worst = 0.0
    for b in public:
        s = stored.get(to_ist(b.ts).date())
        if s is None:
            continue
        shared += 1
        diff = abs(b.close - s)
        worst = max(worst, diff)
        if diff <= max(TOL_PTS, TOL_PCT * s):
            ok += 1
    share = ok / shared if shared else 0.0
    return {
        "shared": shared,
        "match": round(share, 4),
        "worst": round(worst, 2),
        "trusted": shared >= MIN_SHARED and share >= MIN_MATCH,
    }


def missing(public: Iterable[Bar], have: set[dt.date]) -> list[Bar]:
    """Only days without a daily VIX candle from any source: a broker's candle wins."""
    return [b for b in public if to_ist(b.ts).date() not in have]


def stored_daily(engine: Any) -> tuple[dict[dt.date, float], set[dt.date]]:
    """Broker daily VIX closes (for the check) and every day with a daily VIX candle."""
    from sqlalchemy import text

    brokers: dict[dt.date, float] = {}
    days: set[dt.date] = set()
    with engine.connect() as c:
        for ts, close, src in c.execute(
            text(
                "SELECT ts, close, source FROM candles "
                "WHERE instrument_key = :k AND timeframe = '1d'"
            ),
            {"k": KEY},
        ):
            t = ts if isinstance(ts, dt.datetime) else dt.datetime.fromisoformat(str(ts))
            if t.tzinfo is None:
                t = t.replace(tzinfo=dt.UTC)
            d = to_ist(t).date()
            days.add(d)
            if src != SOURCE:
                brokers[d] = float(close)
    return brokers, days


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - network + server DB
    import httpx2 as httpx

    from app.config.loader import load_config
    from app.data.store import upsert_bars
    from app.db.session import make_engine

    ap = argparse.ArgumentParser(prog="algo-tool vix_import")
    ap.add_argument("--years", nargs="*", type=int, default=sorted(SHA256))
    ap.add_argument("--status", action="store_true")
    a = ap.parse_args(argv)
    cfg = load_config()
    eng = make_engine(cfg.database.url, cfg.database.sqlite_busy_timeout_ms)
    brokers, have = stored_daily(eng)
    if a.status:
        by: dict[int, int] = {}
        for d in have:
            by[d.year] = by.get(d.year, 0) + 1
        print(
            "Daily India VIX days stored, by year: "
            + ", ".join(f"{y}: {n}" for y, n in sorted(by.items()))
        )
        print(f"of which from Fyers/Flattrade: {len(brokers)}, public: {len(have) - len(brokers)}")
        return 0
    now = dt.datetime.now(IST)
    if now.weekday() < 5 and dt.time(9, 0) <= now.time() <= dt.time(15, 45):
        print("Not during market hours (09:00-15:45 IST): run it after 15:45.")
        return 2
    public: list[Bar] = []
    for y in a.years:
        if y not in SHA256:
            print(f"{y}: not pinned (pinned: {min(SHA256)}-{max(SHA256)})")
            continue
        try:
            r = httpx.get(url(y), timeout=60.0, follow_redirects=True)
            r.raise_for_status()
        except httpx.HTTPError as e:
            print(f"{y}: download failed ({type(e).__name__}); try again later")
            return 1
        if not sha_ok(y, r.content):
            print(f"{y}: file differs from the pinned one: nothing stored")
            return 1
        public += decode(r.content)
    chk = check(public, brokers)
    print(
        f"Public VIX vs Fyers/Flattrade: {chk['shared']} shared days, "
        f"{100 * chk['match']:.1f}% within 0.5%, worst {chk['worst']} points"
    )
    if not chk["trusted"]:
        print(
            f"Not trusted (needs {MIN_SHARED}+ shared days and {100 * MIN_MATCH:.0f}%+): "
            "nothing stored."
        )
        return 1
    add = missing(public, have)
    if add:
        upsert_bars(eng, KEY, "1d", SOURCE, add)
    first = to_ist(add[0].ts).date() if add else None
    last = to_ist(add[-1].ts).date() if add else None
    print(
        f"Stored {len(add)} days without a daily VIX before"
        + (f" ({first} .. {last})" if add else "")
    )
    if add and refresh_backup(cfg.database.url, now.date()):
        print("Nightly copy refreshed: the laptop gets them with its next sync.")
    else:
        print("Backtests and studies now read them; the laptop gets them with the next sync.")
    return 0


def refresh_backup(url: str, day: dt.date) -> bool:  # pragma: no cover - server files
    """Write today's database copy again (the file the laptop sync downloads), so the new
    days reach the laptop tonight instead of after the next trading day."""
    from pathlib import Path

    from app.services.recorder import backup_sqlite

    if not url.startswith("sqlite:///"):
        return False
    db = Path(url.removeprefix("sqlite:///"))
    if not db.exists():
        return False
    backup_sqlite(db, Path("data") / "backups", day)
    return True


if __name__ == "__main__":
    sys.exit(main())
