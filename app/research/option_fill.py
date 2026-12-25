"""One combined NIFTY option 1-minute history (D119): the free 5-year data set, with its
missing days and minutes filled from first-party sources once it is trusted.

Sources, in order of preference for a minute (a minute already stored is never replaced):
  0  GitHub / Dhan data set (the base)
  2  Fyers' own expired-contract candles, fetched by `dhan_check` (kept in `pending` until
     the history is trusted, then merged; trusted = it matched Fyers, D117/D118)
  1  the engine's own 1-minute option candles (Flattrade/Fyers history saved each day for
     the strikes it saw, about ATM +/- 5)
  3  the per-second archive (D115/D116) rolled up into minutes (ATM +/- 10, from 2026-12-14)

Only the NEAREST expiry of each day is kept, as in the base data set. Everything lands in
`data/options_dhan.db` (`bars.src` says where a minute came from); the engine keeps its own
records for its daily work as before.
"""

from __future__ import annotations

import datetime as dt
import sqlite3
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from app.research import dhan_options as dh

SRC_DHAN, SRC_ENGINE, SRC_FYERS, SRC_ARCHIVE = 0, 1, 2, 3
SRC_NAME = {SRC_DHAN: "github", SRC_ENGINE: "engine", SRC_FYERS: "fyers", SRC_ARCHIVE: "archive"}
FULL_DAY = 375


def migrate(db: sqlite3.Connection) -> None:
    dh.migrate(db)


# ------------------------------------------------------------------ gaps
def holidays(calendar_dir: Path) -> set[str]:
    """NSE holidays from config/calendar/nse_<year>.yaml, plus a "YEAR:<y>" marker for
    each year that has a file (years without one can't tell a holiday from a gap)."""
    import yaml

    out: set[str] = set()
    for f in calendar_dir.glob("nse_*.yaml"):
        y = f.stem.removeprefix("nse_")
        if not y.isdigit():
            continue
        data = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
        out.update(str(h["date"]) for h in data.get("holidays") or [])
        out.add(f"YEAR:{y}")
    return out


def gaps(
    db: sqlite3.Connection,
    today: dt.date,
    hols: set[str],
    traded: set[str] | None = None,
) -> dict[str, Any]:
    """Weekdays with no data (NSE holidays left out), short days, minutes with fewer than
    the 42 strikes, and the stretch after the data set's last day. `traded`: days the
    server has NIFTY index candles for; inside their range a weekday without them was a
    holiday (the 2026 holiday file lists only the holidays still ahead)."""
    days = dict(db.execute("SELECT day, minutes FROM days").fetchall())
    if not days:
        return {
            "missing_days": [],
            "probably_holidays": [],
            "short_days": {},
            "tail_from": None,
            "thin_minutes": 0,
        }
    first = dt.date.fromisoformat(min(days))
    last_full = max(d for d, m in days.items() if m and m >= FULL_DAY - 5)
    missing: list[str] = []
    unknown: list[str] = []
    d = first
    end = today - dt.timedelta(days=1)
    while d <= end:
        s = d.isoformat()
        if d.weekday() < 5 and s not in days and s not in hols:
            if traded and min(traded) <= s <= max(traded):
                (missing if s in traded else unknown).append(s)  # no index data: holiday
            else:
                # without that year's holiday list a missing weekday is most likely a holiday
                (missing if f"YEAR:{d.year}" in hols or not hols else unknown).append(s)
        d += dt.timedelta(days=1)
    short = {
        d: m for d, m in days.items() if m < FULL_DAY - 5 and dt.date.fromisoformat(d).weekday() < 5
    }
    thin = db.execute(
        "SELECT count(*) FROM (SELECT ts FROM bars GROUP BY ts HAVING count(*) < 42)"
    ).fetchone()[0]
    return {
        "missing_days": missing,
        "probably_holidays": unknown,
        "short_days": short,
        "tail_from": (dt.date.fromisoformat(last_full) + dt.timedelta(days=1)).isoformat(),
        "thin_minutes": int(thin),
    }


# ------------------------------------------------------------------ writing
def _expiry_for(db: sqlite3.Connection, day: str, rule: Any) -> str | None:
    r = db.execute("SELECT expiry FROM days WHERE day = ?", (day,)).fetchone()
    if r and r[0]:
        return str(r[0])
    import bisect

    known = sorted(x[0] for x in db.execute("SELECT expiry FROM expiries"))
    if known and known[0] <= day <= known[-1]:
        i = bisect.bisect_left(known, day)
        if i < len(known):
            return str(known[i])
    e = rule(dt.date.fromisoformat(day)) if rule is not None else None
    return e.isoformat() if e else None


def add_rows(
    db: sqlite3.Connection,
    rows: Iterable[tuple[Any, ...]],
    src: int,
    expiry_of_day: dict[str, str | None],
) -> int:
    """(strike, ot, ts, o, h, l, c, v, oi, spot) rows of the day's nearest expiry; a minute
    already stored is kept. Returns the number of minutes added."""
    n0 = db.total_changes
    out = []
    for strike, ot, ts, o, h, lo, c, v, oi, spot in rows:
        out.append((strike, ot, ts, o, h, lo, c, v, oi, None, spot, src))
    db.executemany(
        "INSERT OR IGNORE INTO bars(strike, ot, ts, o, h, l, c, v, oi, iv, spot, src) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        out,
    )
    added = db.total_changes - n0
    for day, exp in expiry_of_day.items():
        a = dh.ist_epoch(dt.date.fromisoformat(day), dt.time(0, 0))
        mins = db.execute(
            "SELECT count(DISTINCT ts) FROM bars WHERE ts BETWEEN ? AND ?", (a, a + 86399)
        ).fetchone()[0]
        if mins:
            db.execute(
                "INSERT INTO days(day, expiry, expiry_src, minutes, file) VALUES (?,?,?,?,?) "
                "ON CONFLICT(day) DO UPDATE SET minutes = excluded.minutes",
                (day, exp, "fill", mins, SRC_NAME[src]),
            )
    db.commit()
    return added


def merge_pending(db: sqlite3.Connection) -> int:
    """Fyers candles kept by `dhan_check` -> the combined history (only once trusted)."""
    rows = list(db.execute("SELECT strike, ot, ts, o, h, l, c, v, oi, expiry FROM pending"))
    by_day: dict[str, list[Any]] = {}
    exp_of: dict[str, str] = {}
    for r in rows:
        day = dh.ist_day(r[2])
        exp = db.execute("SELECT expiry FROM days WHERE day = ?", (day,)).fetchone()
        if exp and exp[0] and exp[0] != r[9]:
            continue  # not the day's nearest expiry
        by_day.setdefault(day, []).append((*r[:9], None))
        exp_of[day] = r[9]
    added = 0
    for day, rs in by_day.items():
        added += add_rows(db, rs, SRC_FYERS, {day: exp_of[day]})
    db.execute("DELETE FROM pending")
    db.commit()
    return added


def keep_pending(
    db: sqlite3.Connection, expiry: str, strike: int, ot: int, resp: dict[str, Any]
) -> int:
    cols = list(resp.get("columns") or ["timestamp", "open", "high", "low", "close", "volume"])
    ix = {c: cols.index(c) for c in cols}
    rows = []
    for r in resp.get("candles") or []:
        try:
            oi = r[ix["open_interest"]] if "open_interest" in ix else None
            rows.append(
                (
                    strike,
                    ot,
                    int(r[ix["timestamp"]]),
                    dh.p(r[ix["open"]]),
                    dh.p(r[ix["high"]]),
                    dh.p(r[ix["low"]]),
                    dh.p(r[ix["close"]]),
                    int(r[ix["volume"]] or 0),
                    int(oi) if oi is not None else None,
                    expiry,
                )
            )
        except (IndexError, KeyError, TypeError, ValueError):
            continue
    db.executemany("INSERT OR IGNORE INTO pending VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
    db.commit()
    return len(rows)


def fill_from_engine(
    db: sqlite3.Connection, engine: Any, days: list[str], rule: Any
) -> dict[str, int]:
    """The engine's own 1-minute option candles of `days` (nearest expiry only)."""
    from sqlalchemy import text

    from app.data.store import load_bars
    from app.research.dataset import SOURCES

    out: dict[str, int] = {}
    for day in days:
        exp = _expiry_for(db, day, rule)
        if exp is None:
            continue
        d = dt.date.fromisoformat(day)
        with engine.connect() as c:
            keys = [
                r[0]
                for r in c.execute(
                    text(
                        "SELECT DISTINCT instrument_key FROM candles WHERE timeframe = '1m' "
                        "AND instrument_key LIKE :k"
                    ),
                    {"k": f"OPT|NIFTY|{exp}|%"},
                )
            ]
        spot = {
            int(b.ts.timestamp()): dh.p(b.close)
            for b in load_bars(engine, "INDEX|NIFTY", "1m", SOURCES, d, d)
        }
        rows = []
        for k in keys:
            _, _, _, strike_s, side = k.split("|")
            strike, ot = round(float(strike_s)), dh.CE if side == "CE" else dh.PE
            for b in load_bars(engine, k, "1m", SOURCES, d, d):
                ts = int(b.ts.timestamp())
                if dh.ist_day(ts) != day:
                    continue
                rows.append(
                    (
                        strike,
                        ot,
                        ts,
                        dh.p(b.open),
                        dh.p(b.high),
                        dh.p(b.low),
                        dh.p(b.close),
                        int(b.volume or 0),
                        b.oi,
                        spot.get(ts),
                    )
                )
        if rows:
            out[day] = add_rows(db, rows, SRC_ENGINE, {day: exp})
    return out


def fill_from_archive(
    db: sqlite3.Connection, root: Path, days: list[str], rule: Any
) -> dict[str, int]:
    """Per-second archive rows rolled up into 1-minute candles (nearest expiry only)."""
    import gc

    from app.research.tickarchive import day_path, read_day, section_keys

    out: dict[str, int] = {}
    for day in days:
        d = dt.date.fromisoformat(day)
        p = day_path(root, "sec", d)
        if not p.exists():
            continue
        exp = _expiry_for(db, day, rule)
        if exp is None:
            continue
        prefix = f"OPT|NIFTY|{exp}|"
        wanted = {k for k in section_keys(p) if k == "INDEX|NIFTY" or k.startswith(prefix)}
        if not wanted:
            continue
        data = read_day(root, d, "sec", wanted)
        spot_rows = data.get("INDEX|NIFTY", [])
        base = dh.ist_epoch(d, dt.time(0, 0))
        spot: dict[int, int] = {}
        for r in spot_rows:
            if r["t"] is not None and r["ltp"] is not None:
                spot[base + (r["t"] // 60) * 60] = r["ltp"]
        rows = []
        for key, secs in data.items():
            parts = key.split("|")
            if len(parts) != 5 or parts[0] != "OPT" or parts[1] != "NIFTY" or parts[2] != exp:
                continue
            strike, ot = round(float(parts[3])), dh.CE if parts[4] == "CE" else dh.PE
            rows += minute_rows(secs, base, strike, ot, spot)
        if rows:
            out[day] = add_rows(db, rows, SRC_ARCHIVE, {day: exp})
        del data, rows, spot, spot_rows
        gc.collect()
    return out


def minute_rows(
    secs: list[dict[str, int | None]], base: int, strike: int, ot: int, spot: dict[int, int]
) -> list[tuple[int, int, int, int, int, int, int, int, int | None, int | None]]:
    out = []
    cur: dict[str, Any] | None = None
    vol_before: int | None = None
    for r in sorted(secs, key=lambda x: x["t"] or 0):
        t, ltp = r["t"], r["ltp"]
        if t is None or ltp is None:
            continue
        m = t // 60
        if not (33300 // 60 <= m <= 55740 // 60):  # 09:15 .. 15:29 IST
            continue
        hi, lo = r["hi"] or ltp, r["lo"] or ltp
        if cur is None or cur["m"] != m:
            if cur is not None:
                out.append(_close_minute(cur, base, strike, ot, spot))
                vol_before = cur["vol"]
            cur = {
                "m": m,
                "o": ltp,
                "h": hi,
                "l": lo,
                "c": ltp,
                "vol0": vol_before,
                "vol": r["vol"],
                "oi": r["oi"],
            }
        else:
            cur["h"], cur["l"], cur["c"] = max(cur["h"], hi), min(cur["l"], lo), ltp
            if r["vol"] is not None:
                cur["vol"] = r["vol"]
            if r["oi"] is not None:
                cur["oi"] = r["oi"]
    if cur is not None:
        out.append(_close_minute(cur, base, strike, ot, spot))
    return out


def _close_minute(
    c: dict[str, Any], base: int, strike: int, ot: int, spot: dict[int, int]
) -> tuple[int, int, int, int, int, int, int, int, int | None, int | None]:
    ts = base + c["m"] * 60
    v = (c["vol"] - c["vol0"]) if c["vol"] is not None and c["vol0"] is not None else 0
    o, h, lo, cl = c["o"], c["h"], c["l"], c["c"]
    return (strike, ot, ts, o, max(h, o, cl), min(lo, o, cl), cl, max(0, v), c["oi"], spot.get(ts))


def traded_days(engine: Any) -> set[str]:
    """IST days the server holds NIFTY index 1-minute session candles for (timestamps are
    stored as naive UTC text; 09:15-15:29 IST is 03:45-09:59 UTC, the same date)."""
    from sqlalchemy import text

    with engine.connect() as c:
        return {
            str(r[0])
            for r in c.execute(
                text(
                    "SELECT DISTINCT substr(ts, 1, 10) FROM candles "
                    "WHERE instrument_key = 'INDEX|NIFTY' AND timeframe = '1m' "
                    "AND substr(ts, 12, 5) BETWEEN '03:45' AND '09:59'"
                )
            )
        }


def fill(
    db: sqlite3.Connection,
    engine: Any,
    archive_root: Path,
    today: dt.date,
    hols: set[str],
    rule: Any,
) -> dict[str, Any]:
    """Fill every day that needs it, from every first-party source. Only when trusted."""
    migrate(db)
    if not dh.trust_summary(db)["trusted"]:
        return {"trusted": False}
    pend = merge_pending(db)
    g = gaps(db, today, hols, traded_days(engine) if engine is not None else None)
    want = set(g["missing_days"]) | set(g["short_days"])
    tail = dt.date.fromisoformat(g["tail_from"]) if g["tail_from"] else today
    d = tail
    while d < today:
        if d.weekday() < 5 and d.isoformat() not in hols:
            want.add(d.isoformat())
        d += dt.timedelta(days=1)
    days = sorted(want)
    eng = fill_from_engine(db, engine, days, rule) if engine is not None else {}
    arc = fill_from_archive(db, archive_root, days, rule)
    return {
        "trusted": True,
        "fyers_minutes": pend,
        "engine_minutes": sum(eng.values()),
        "engine_days": sorted(eng),
        "archive_minutes": sum(arc.values()),
        "archive_days": sorted(arc),
        "days_wanted": len(days),
    }
