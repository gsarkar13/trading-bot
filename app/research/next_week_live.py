"""Daily recorder of NEXT week's NIFTY option candles (D154), on the server after the close.

The public data sets hold next week's contract only around monthly expiries and up to
Dec 2025 (D153), so from now on the server keeps it itself: after the close it asks
Flattrade for the 1-minute candles of next week's contract (strikes at the money
+/- 10 at every minute, calls and puts) and stores them in `data/options_next_live.db`,
the same layout as the 5-year history (`days.expiry` = the contract stored that day).
A contract's history can only be asked for while it trades, so each run also fills the
earlier days of the last two weeks whose next-week contract is still live.

Nothing is stored on trust. A day is kept only when:
  * it has at least MIN_MINUTES minutes of the at-the-money call and put
  * call minus put matches the index minus the strike (put-call parity) within
    PARITY_POINTS (median over the strikes at the money +/- 5, every minute): the candles
    are this underlying's calls and puts, not swapped or another instrument
  * where the history already holds the CURRENT week's contract that day, next week's
    at-the-money straddle is dearer on the median minute (it has more time left): the
    candles are next week's contract, not this week's
Otherwise the day is left out and tried again next run while the contract still trades.
"""

from __future__ import annotations

import datetime as dt
import sqlite3
import statistics
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.core.timeutil import IST
from app.data.bars import Bar
from app.research import dhan_options as dh

LIVE_PATH = Path("data") / "options_next_live.db"
STEP = 50
BAND = 10  # strikes each side of the money, like the 5-year history
MIN_MINUTES = 300
PARITY_POINTS = 120.0  # |(C - P) - (S - K)|, median; next week's carry is ~50 points
LOOKBACK = 10  # trading days back to fill while the contract still trades
SRC_FLATTRADE = 4  # src column: 0 GitHub, 1 engine, 2 Fyers, 3 archive (D119), 4 this


@dataclass
class DayResult:
    day: dt.date
    expiry: dt.date
    stored: bool
    why: str
    minutes: int = 0
    strikes: int = 0


@dataclass
class RunResult:
    days: list[DayResult] = field(default_factory=list)
    calls: int = 0

    def line(self) -> str:
        kept = [d for d in self.days if d.stored]
        bad = [d for d in self.days if not d.stored]
        s = f"next week's options: {len(kept)} day(s) stored"
        if kept:
            s += " (" + ", ".join(f"{d.day:%d %b} -> {d.expiry:%d %b}" for d in kept) + ")"
        if bad:
            s += "; not stored: " + "; ".join(f"{d.day:%d %b}: {d.why}" for d in bad)
        return s + f"; {self.calls} requests"


def next_expiry(d: dt.date, expiries: Sequence[dt.date]) -> dt.date | None:
    """Next week's contract on day d: the expiry after the nearest one on or after d."""
    later = [e for e in sorted(expiries) if e >= d]
    return later[1] if len(later) > 1 else None


def plan(
    today: dt.date,
    trading_days: Sequence[dt.date],
    expiries: Sequence[dt.date],
    stored: Iterable[str],
    lookback: int = LOOKBACK,
) -> list[tuple[dt.date, dt.date]]:
    """(day, next week's expiry) to fetch: the last `lookback` trading days up to today,
    not stored yet, whose next-week contract still trades today."""
    have = set(stored)
    days = [d for d in sorted(set(trading_days)) if d <= today][-lookback:]
    out = []
    for d in days:
        n = next_expiry(d, expiries)
        if n is None or n < today or d.isoformat() in have:
            continue
        out.append((d, n))
    return out


def strikes_for(low: float, high: float) -> list[int]:
    lo = int(low // STEP) * STEP - BAND * STEP
    hi = int(-(-high // STEP)) * STEP + BAND * STEP
    return list(range(lo, hi + STEP, STEP))


def _paise(x: float) -> int:
    return round(x * 100)


def check_day(
    calls: dict[int, dict[int, Bar]],
    puts: dict[int, dict[int, Bar]],
    spot: dict[int, float],
    current_straddle: dict[int, float] | None,
) -> tuple[bool, str, int]:
    """(ok, why, minutes) for one day's candles: strike -> ts -> bar."""
    parity: list[float] = []
    straddle: list[float] = []
    minutes = 0
    for ts, s in spot.items():
        k = round(s / STEP) * STEP
        c, p = calls.get(k, {}).get(ts), puts.get(k, {}).get(ts)
        if c is None or p is None:
            continue
        minutes += 1
        # parity on the strikes around the money (+/- 5): swapped or foreign candles fail
        for kk in range(k - 5 * STEP, k + 6 * STEP, STEP):
            ck, pk = calls.get(kk, {}).get(ts), puts.get(kk, {}).get(ts)
            if ck is not None and pk is not None:
                parity.append(abs((ck.close - pk.close) - (s - kk)))
        if current_straddle is not None and ts in current_straddle:
            straddle.append((c.close + p.close) - current_straddle[ts])
    if minutes < MIN_MINUTES:
        return False, f"only {minutes} at-the-money minutes", minutes
    med = statistics.median(parity)
    if med > PARITY_POINTS:
        return False, f"call - put off parity by {med:.0f} points", minutes
    if straddle and statistics.median(straddle) <= 0:
        return False, "not dearer than this week's contract", minutes
    return True, f"parity within {med:.0f} points", minutes


def store_day(
    db: sqlite3.Connection,
    day: dt.date,
    expiry: dt.date,
    calls: dict[int, dict[int, Bar]],
    puts: dict[int, dict[int, Bar]],
    spot: dict[int, float],
) -> int:
    """Rows of strikes within ATM +/- BAND at their minute; returns the minutes stored."""
    rows = []
    for ot, book in ((dh.CE, calls), (dh.PE, puts)):
        for k, bars in book.items():
            for ts, b in bars.items():
                s = spot.get(ts)
                if s is None or abs(k - round(s / STEP) * STEP) > BAND * STEP:
                    continue
                rows.append(
                    (
                        k,
                        ot,
                        ts,
                        _paise(b.open),
                        _paise(b.high),
                        _paise(b.low),
                        _paise(b.close),
                        b.volume,
                        b.oi,
                        None,
                        _paise(s),
                        SRC_FLATTRADE,
                    )
                )
    db.executemany(
        "INSERT OR REPLACE INTO bars(strike, ot, ts, o, h, l, c, v, oi, iv, spot, src) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        rows,
    )
    minutes = len({r[2] for r in rows})
    db.execute(
        "INSERT OR REPLACE INTO days(day, expiry, expiry_src, minutes, file) VALUES (?,?,?,?,?)",
        (day.isoformat(), expiry.isoformat(), "flattrade", minutes, "flattrade"),
    )
    db.commit()
    return minutes


def _by_ts(bars: Sequence[Bar], day: dt.date) -> dict[int, Bar]:
    return {int(b.ts.timestamp()): b for b in bars if b.ts.astimezone(IST).date() == day}


def run(
    db: sqlite3.Connection,
    today: dt.date,
    trading_days: Sequence[dt.date],
    expiries: Sequence[dt.date],
    candles: Callable[[str, dt.date, int | None, str | None, dt.date], list[Bar]],
    current: Any = None,
    lookback: int = LOOKBACK,
    log: Callable[[str], None] = lambda s: None,
) -> RunResult:
    """`candles(kind, expiry, strike, ot, day)` returns one day's 1-minute bars: kind
    "INDEX" (expiry/strike/ot unused) or "OPT". `current`: the 5-year history (DhanOptions)
    for the current-week check, or None."""
    out = RunResult()
    stored = [r[0] for r in db.execute("SELECT day FROM days")]
    for day, exp in plan(today, trading_days, expiries, stored, lookback):
        out.calls += 1
        idx = _by_ts(candles("INDEX", exp, None, None, day), day)
        if not idx:
            out.days.append(DayResult(day, exp, False, "no index candles"))
            continue
        spot = {ts: b.close for ts, b in idx.items()}
        ks = strikes_for(min(b.low for b in idx.values()), max(b.high for b in idx.values()))
        calls: dict[int, dict[int, Bar]] = {}
        puts: dict[int, dict[int, Bar]] = {}
        for k in ks:
            for ot, book in (("CE", calls), ("PE", puts)):
                out.calls += 1
                got = _by_ts(candles("OPT", exp, k, ot, day), day)
                if got:
                    book[k] = got
        cur_straddle: dict[int, float] | None = None
        if current is not None:
            cur_exp = next(e for e in sorted(expiries) if e >= day)
            got_cur: dict[int, float] = {}
            for ts, s in spot.items():
                k = round(s / STEP) * STEP
                cb = current.contract(cur_exp, k, "CE")
                pb = current.contract(cur_exp, k, "PE")
                at = dt.datetime.fromtimestamp(ts, dt.UTC)
                if at in cb and at in pb:
                    got_cur[ts] = cb[at].close + pb[at].close
            cur_straddle = got_cur or None
        ok, why, minutes = check_day(calls, puts, spot, cur_straddle)
        if not ok:
            out.days.append(DayResult(day, exp, False, why, minutes, len(calls)))
            log(f"{day}: {why}")
            continue
        n = store_day(db, day, exp, calls, puts, spot)
        out.days.append(DayResult(day, exp, True, why, n, len(calls)))
        log(f"{day}: next week ({exp}) stored, {n} minutes, {why}")
    return out


def connect(path: Path | None = None) -> sqlite3.Connection:
    return dh.connect(path or LIVE_PATH)
