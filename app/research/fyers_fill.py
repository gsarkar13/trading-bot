"""Fill data gaps from Fyers' expired-contract candles (D169).

Fyers' Standard plan serves 1-minute candles of expired F&O contracts for about two years
(D118), at 10 requests a day; one request is one contract. Two gaps fit that budget:

  * NIFTY futures 1-minute candles (volume, VWAP) before the server started recording them
    (2025-12-18): one request per monthly contract, about a dozen in all;
  * days missing from the NIFTY option history (`data/options_dhan.db`) inside those two
    years: the strikes around the money of each missing day (ATM +- `width` strikes),
    nearest the money first.

Older data, BANKNIFTY and next week's options are out of reach at this rate (D169).
Pure planning here; the Fyers calls are in `app.tools.fyers_fill`.
"""

from __future__ import annotations

import datetime as dt
import sqlite3
import statistics
from collections.abc import Iterable, Sequence
from typing import Any

from app.core.timeutil import from_epoch, to_ist
from app.data.bars import Bar

FYERS_DAYS = 700  # expired intraday candles reach back about two years (D118)
STEP = 50  # NIFTY strike step
MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")


def migrate(db: sqlite3.Connection) -> None:
    db.execute(
        "CREATE TABLE IF NOT EXISTS fyers_fill (symbol TEXT PRIMARY KEY, kind TEXT, "
        "fetched_on TEXT, rows INTEGER, note TEXT)"
    )
    db.commit()


def tried(db: sqlite3.Connection) -> set[str]:
    return {r[0] for r in db.execute("SELECT symbol FROM fyers_fill")}


def mark(db: sqlite3.Connection, symbol: str, kind: str, day: str, rows: int, note: str) -> None:
    db.execute(
        "INSERT OR REPLACE INTO fyers_fill VALUES (?,?,?,?,?)", (symbol, kind, day, rows, note)
    )
    db.commit()


def monthly_expiries(expiries: Iterable[str]) -> list[dt.date]:
    """The last expiry of each month: the monthly contracts (futures expire with them)."""
    last: dict[tuple[int, int], dt.date] = {}
    for e in expiries:
        d = dt.date.fromisoformat(str(e)[:10])
        k = (d.year, d.month)
        if k not in last or d > last[k]:
            last[k] = d
    return sorted(last.values())


def front_expiry(day: dt.date, monthly: Sequence[dt.date], roll_days: int = 3) -> dt.date | None:
    """The recorder's front month: rolled when fewer than `roll_days` weekdays are left
    before expiry (as `app.services.archive.front_future`). None when unknown."""
    exps = [e for e in monthly if e >= day]
    if not exps:
        return None
    first = exps[0]
    wd = sum(
        1 for i in range(1, (first - day).days + 1) if (day + dt.timedelta(days=i)).weekday() < 5
    )
    if wd < roll_days:
        # the recorder has rolled; if the next monthly expiry is not known yet (the list
        # holds expired contracts only) the day is left out rather than guessed
        return exps[1] if len(exps) > 1 else None
    return first


def future_windows(
    monthly: Sequence[dt.date], start: dt.date, end: dt.date, roll_days: int = 3
) -> list[tuple[dt.date, list[dt.date]]]:
    """(contract expiry, the weekdays it is the front month) for start..end."""
    out: dict[dt.date, list[dt.date]] = {}
    d = start
    while d <= end:
        if d.weekday() < 5:
            e = front_expiry(d, monthly, roll_days)
            if e is not None:
                out.setdefault(e, []).append(d)
        d += dt.timedelta(days=1)
    return sorted(out.items())


def future_symbol(underlying: str, expiry: dt.date) -> str:
    return f"NSE:{underlying}{expiry:%y}{MONTHS[expiry.month - 1]}FUT"


def bars_from(resp: dict[str, Any], days: set[dt.date] | None = None) -> list[Bar]:
    """Fyers candle rows -> Bars (UTC open times), only on `days` (IST) if given."""
    cols = list(resp.get("columns") or ["timestamp", "open", "high", "low", "close", "volume"])
    ix = {c: i for i, c in enumerate(cols)}
    out = []
    for r in resp.get("candles") or []:
        try:
            ts = from_epoch(int(r[ix["timestamp"]]))
            if days is not None and to_ist(ts).date() not in days:
                continue
            oi = r[ix["open_interest"]] if "open_interest" in ix else None
            out.append(
                Bar(
                    ts,
                    float(r[ix["open"]]),
                    float(r[ix["high"]]),
                    float(r[ix["low"]]),
                    float(r[ix["close"]]),
                    int(r[ix["volume"]] or 0),
                    int(oi) if oi is not None else None,
                )
            )
        except (IndexError, KeyError, TypeError, ValueError):
            continue
    return out


def permanent(err: Exception) -> bool:
    """A refusal that will not change on a retry: Fyers' -50 / invalid input / no data.
    Network errors, timeouts and 5xx are worth trying again another day."""
    m = str(err).lower()
    return "-50" in m or "invalid" in m or "no data" in m or "no_data" in m


def atm(closes: Sequence[float]) -> int | None:
    return round(statistics.median(closes) / STEP) * STEP if closes else None


def option_plan(
    missing: dict[str, tuple[str, int]], width: int = 3
) -> list[tuple[str, int, int, dt.date, dt.date]]:
    """`missing`: day -> (its contract's expiry, that day's ATM strike). Returns
    (expiry, strike, ot, first day, last day) per contract, nearest the money first, so a
    partial budget buys the most useful candles. ot: 0 = CE, 1 = PE (as dhan_options)."""
    want: dict[tuple[str, int, int], list[dt.date]] = {}
    dist: dict[tuple[str, int, int], int] = {}
    for day, (exp, k0) in missing.items():
        for off in range(-width, width + 1):
            k = k0 + off * STEP
            for ot in (0, 1):
                key = (exp, k, ot)
                want.setdefault(key, []).append(dt.date.fromisoformat(day))
                dist[key] = min(dist.get(key, 99), abs(off))
    order = sorted(want, key=lambda c: (dist[c], c[0], c[1], c[2]))
    return [(e, k, ot, min(want[(e, k, ot)]), max(want[(e, k, ot)])) for e, k, ot in order]
