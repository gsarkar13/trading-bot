"""1-minute history of the 50 NIFTY stocks (D138), for breadth and heavyweight signals.
Source: the public data set BharathPESU/nifty50-1min-data on Hugging Face (MIT licence;
1-minute OHLCV of about 100 NSE stocks plus NIFTY 50 and NIFTY BANK, Jan 2015 - 8 Apr
2026), pinned to a commit and each file's SHA-256 (stocks_manifest.json). Only the NIFTY
50 members of Nov 2021 - Apr 2026 are taken (including those that left the index), and
only minutes from Nov 2021 (the span of the 5-year option history); the studies use each
stock only on days it was in the index (MEMBERSHIP, from NSE's semi-annual changes), so
the basket never knows the future (Codex on PR #85). HDFC Ltd (until Jul 2023) and UPL
(until Mar 2024) are not in the data set and are missing on those days. The data set's
own NIFTY 50 minutes are checked against the trusted NIFTY minutes first; if they
disagree, nothing is stored. Prices are not adjusted for splits or bonuses, which is
harmless here: every signal uses moves WITHIN a day. Stored in data/stocks_1m.db (closes
in paise, volume) by symbol and minute.
"""

from __future__ import annotations

import csv
import datetime as dt
import json
import sqlite3
from array import array
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from app.core.timeutil import IST
from app.research import day0_options as d0

DB_PATH = Path("data") / "stocks_1m.db"
CACHE = Path("data") / "stocks_cache"
MANIFEST = Path(__file__).with_name("stocks_manifest.json")
FROM = dt.date(2021, 11, 1)
INDEX = "NIFTY"
# the ten largest NIFTY weights (late 2025), for the lead-lag signal
HEAVY = (
    "HDFCBANK",
    "ICICIBANK",
    "RELIANCE",
    "INFY",
    "BHARTIARTL",
    "LT",
    "ITC",
    "TCS",
    "AXISBANK",
    "KOTAKBANK",
)
# NIFTY 50 membership changes since Nov 2021 (NSE press releases; effective dates). A
# stock not listed here was a member throughout. (first day in, first day out); None = open.
MEMBERSHIP: dict[str, tuple[dt.date | None, dt.date | None]] = {
    "IOC": (None, dt.date(2022, 3, 31)),
    "APOLLOHOSP": (dt.date(2022, 3, 31), None),
    "SHREECEM": (None, dt.date(2022, 9, 30)),
    "ADANIENT": (dt.date(2022, 9, 30), None),
    "LTIM": (dt.date(2023, 7, 13), dt.date(2024, 9, 30)),
    "SHRIRAMFIN": (dt.date(2024, 3, 28), None),
    "DIVISLAB": (None, dt.date(2024, 9, 30)),
    "TRENT": (dt.date(2024, 9, 30), None),
    "BEL": (dt.date(2024, 9, 30), None),
    "BPCL": (None, dt.date(2025, 3, 28)),
    "BRITANNIA": (None, dt.date(2025, 3, 28)),
    "JIOFIN": (dt.date(2025, 3, 28), None),
    "ETERNAL": (dt.date(2025, 3, 28), None),
    "HEROMOTOCO": (None, dt.date(2025, 9, 30)),
    "INDUSINDBK": (None, dt.date(2025, 9, 30)),
    "INDIGO": (dt.date(2025, 9, 30), None),
    "MAXHEALTH": (dt.date(2025, 9, 30), None),
}


def member(sym: str, d: dt.date) -> bool:
    """Was `sym` in NIFTY 50 on day d?"""
    a, b = MEMBERSHIP.get(sym, (None, None))
    return (a is None or d >= a) and (b is None or d < b)


MIN_COMPARED = 50_000
MIN_AGREE = 0.98  # share of minutes whose close is within 0.02% of the trusted one

SCHEMA = """
CREATE TABLE IF NOT EXISTS bars(
  sym TEXT, ts INTEGER, c INTEGER, v INTEGER, PRIMARY KEY(sym, ts)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS files(sym TEXT PRIMARY KEY, sha256 TEXT, rows INTEGER);
CREATE TABLE IF NOT EXISTS checks(name TEXT PRIMARY KEY, value TEXT);
"""


def manifest() -> dict[str, Any]:
    with MANIFEST.open() as f:
        return dict(json.load(f))


def connect(path: Path | None = None) -> sqlite3.Connection:
    path = path or DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=30)
    db.executescript(SCHEMA)
    return db


def rows(text: Iterator[str], start: dt.date = FROM) -> Iterator[tuple[int, int, int]]:
    """(epoch second of the minute's start, close in paise, volume) from the CSV lines
    (naive IST timestamps), from `start` on, session minutes only."""
    first = start.isoformat()
    for r in csv.DictReader(text):
        stamp = r.get("date") or ""
        if stamp < first:
            continue
        t = dt.datetime.fromisoformat(stamp)
        if not (dt.time(9, 15) <= t.time() <= dt.time(15, 29)):
            continue
        c = float(r["close"])
        if c <= 0:
            continue
        yield int(t.replace(tzinfo=IST).timestamp()), round(c * 100), int(float(r["volume"] or 0))


def agreement(theirs: dict[int, int], ours: dict[int, float]) -> dict[str, Any]:
    both = [t for t in theirs if t in ours]
    if not both:
        return {"minutes_compared": 0, "within_0.02pct": 0.0}
    near = sum(abs(theirs[t] / 100 - ours[t]) <= max(0.5, 0.0002 * ours[t]) for t in both)
    return {"minutes_compared": len(both), "within_0.02pct": round(near / len(both), 4)}


def run(
    trusted: dict[int, float],
    path: Path | None = None,
    cache: Path | None = None,
    get: Callable[[str, Path], None] = d0.download,
    keep: bool = False,
    log: Callable[[str], None] = print,
    man: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Check the data set's NIFTY against `trusted` (epoch -> close), then store the
    stocks. Raises ValueError when the check fails (nothing stored)."""
    man = man or manifest()
    cache = cache or CACHE
    db = connect(path)
    files = man["files"]

    def fetch(sym: str) -> Path:
        name, halves, size = files[sym]
        return d0.fetch(
            man["repo"], man["revision"], name.replace(" ", "%20"), "".join(halves), size,
            cache, get,
        )  # fmt: skip

    p = fetch(INDEX)
    with p.open(newline="") as f:
        nifty = {t: c for t, c, _ in rows(f)}
    check = agreement(nifty, trusted)
    log(f"Data set's NIFTY vs the trusted minutes: {check}")
    db.execute("INSERT OR REPLACE INTO checks VALUES ('nifty', ?)", (json.dumps(check),))
    db.commit()
    if check["minutes_compared"] < MIN_COMPARED or check["within_0.02pct"] < MIN_AGREE:
        db.close()
        raise ValueError(f"the data set's NIFTY does not match ours ({check}): nothing stored")
    if not keep:
        p.unlink(missing_ok=True)
    done = {s for (s,) in db.execute("SELECT sym FROM files")}
    stored: dict[str, int] = {}
    for n, sym in enumerate(s for s in files if s != INDEX):
        if sym in done:
            continue
        p = fetch(sym)
        with p.open(newline="") as f:
            got = list(rows(f))
        db.executemany(
            "INSERT OR REPLACE INTO bars VALUES (?,?,?,?)", [(sym, t, c, v) for t, c, v in got]
        )
        db.execute(
            "INSERT OR REPLACE INTO files VALUES (?,?,?)", (sym, "".join(files[sym][1]), len(got))
        )
        db.commit()
        stored[sym] = len(got)
        if not keep:
            p.unlink(missing_ok=True)
        log(f"  {n + 1}/{len(files) - 1} {sym}: {len(got):,} minutes")
    span = db.execute("SELECT min(ts), max(ts), count(DISTINCT sym) FROM bars").fetchone()
    db.close()
    return {
        "nifty_check": check,
        "stored_now": stored,
        "symbols": span[2],
        "first": dt.datetime.fromtimestamp(span[0], IST).date().isoformat() if span[0] else None,
        "last": dt.datetime.fromtimestamp(span[1], IST).date().isoformat() if span[1] else None,
    }


def aligned(ts: list[dt.datetime], path: Path | None = None) -> dict[str, array[float]]:
    """Each stored stock's close at every NIFTY minute `ts` (bar starts), carried forward
    within the day when a minute is missing, 0.0 before its first minute of the day."""
    path = path or DB_PATH
    if not path.exists():
        return {}
    pos = {int(t.timestamp()): i for i, t in enumerate(ts)}
    day = [t.astimezone(IST).date() for t in ts]
    out: dict[str, array[float]] = {}
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        syms = [s for (s,) in con.execute("SELECT sym FROM files ORDER BY sym")]
        for sym in syms:
            px = array("f", bytes(4 * len(ts)))
            for t, c in con.execute("SELECT ts, c FROM bars WHERE sym = ? ORDER BY ts", (sym,)):
                i = pos.get(t)
                if i is not None:
                    px[i] = c / 100
            for i in range(1, len(ts)):  # carry forward within the day
                if px[i] == 0.0 and day[i] == day[i - 1]:
                    px[i] = px[i - 1]
            out[sym] = px
    finally:
        con.close()
    return out
