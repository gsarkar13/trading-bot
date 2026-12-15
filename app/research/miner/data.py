"""Market data for the miner: NIFTY 1-minute candles, trading days, each day's place in
the weekly expiry cycle, daily VIX and a per-minute option-volume proxy."""

from __future__ import annotations

import bisect
import datetime as dt
import gzip
import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.core.timeutil import IST, to_ist
from app.data.bars import Bar

# Day types by trading days left to the weekly expiry (D126). With today's Tuesday expiry:
# Mon = Day4, Fri = Day3, Thu = Day2, Wed = Day1. The expiry day itself is Day0 (D131): the
# expiring contract is never traded, the day trades NEXT week's contract (5 days out).
DAY_TYPES = {0: "Day0", 1: "Day4", 2: "Day3", 3: "Day2", 4: "Day1"}
SHORT_DAY_MINUTES = 200  # a Diwali Muhurat hour is not a trading day for expiries


def day_type(dte: int) -> str:
    return DAY_TYPES.get(dte, "Day1")


@dataclass
class Minute:
    """Plain per-minute arrays (fast to scan in pure Python)."""

    ts: list[dt.datetime] = field(default_factory=list)  # bar start, UTC
    o: list[float] = field(default_factory=list)
    h: list[float] = field(default_factory=list)
    lo: list[float] = field(default_factory=list)
    c: list[float] = field(default_factory=list)
    mod: list[int] = field(default_factory=list)  # IST minute of day (555 = 09:15)
    day: list[int] = field(default_factory=list)  # index into MinerData.days
    vol: list[float] = field(default_factory=list)  # option-volume proxy (0 = unknown)

    def __len__(self) -> int:
        return len(self.ts)


@dataclass
class MinerData:
    m: Minute
    days: list[dt.date]
    day_start: list[int]  # first minute index of each day
    day_end: list[int]  # one past the last minute index of each day
    dte: list[int]  # trading days left to that day's weekly expiry (0 = expiry day)
    expiry: list[dt.date | None]
    vix_prev: list[float | None]  # India VIX close of the previous day
    prior: list[tuple[float, float, float] | None]  # previous day's high, low, close


def build(
    bars: list[Bar],
    expiries: list[dt.date],
    vix_daily: dict[dt.date, float],
    opt_vol: dict[int, float] | None = None,
    daily: dict[dt.date, tuple[float, float, float]] | None = None,
    vix_prior: Callable[[dt.date], float | None] | None = None,
) -> MinerData:
    m = Minute()
    days: list[dt.date] = []
    starts: list[int] = []
    ends: list[int] = []
    for b in bars:
        t = to_ist(b.ts)
        d = t.date()
        if not days or days[-1] != d:
            if days:
                ends.append(len(m))
            days.append(d)
            starts.append(len(m))
        m.ts.append(b.ts)
        m.o.append(b.open)
        m.h.append(b.high)
        m.lo.append(b.low)
        m.c.append(b.close)
        m.mod.append(t.hour * 60 + t.minute)
        m.day.append(len(days) - 1)
        m.vol.append(float((opt_vol or {}).get(int(b.ts.timestamp()), 0.0)))
    if days:
        ends.append(len(m))
    full = [d for i, d in enumerate(days) if ends[i] - starts[i] >= SHORT_DAY_MINUTES]
    dte, exp = [], []
    for d in days:
        e = next_expiry(expiries, d)
        exp.append(e)
        dte.append(trading_days_between(full, d, e) if e else 4)
    vk = sorted(vix_daily)
    vprev: list[float | None] = []
    for d in days:
        if vix_prior is not None:  # the live rule (D144): daily close, else last minute
            vprev.append(vix_prior(d))
            continue
        i = bisect.bisect_left(vk, d) - 1
        vprev.append(vix_daily[vk[i]] if i >= 0 else None)
    # previous trading day's high/low/close: the stored daily bar (NSE's official close)
    # where there is one, else built from that day's minutes
    prior: list[tuple[float, float, float] | None] = [None]
    for i in range(1, len(days)):
        p = days[i - 1]
        a, z = starts[i - 1], ends[i - 1]
        built = (max(m.h[a:z]), min(m.lo[a:z]), m.c[z - 1])
        prior.append((daily or {}).get(p, built))
    return MinerData(m, days, starts, ends, dte, exp, vprev, prior)


def next_expiry(expiries: list[dt.date], d: dt.date) -> dt.date | None:
    i = bisect.bisect_left(expiries, d)
    return expiries[i] if i < len(expiries) else None


def trading_days_between(full_days: list[dt.date], d: dt.date, e: dt.date) -> int:
    """Trading days after d up to and including e (0 when d is the expiry day)."""
    if e <= d:
        return 0
    return bisect.bisect_right(full_days, e) - bisect.bisect_right(full_days, d)


def option_volume(store: Path, cache: Path | None = None) -> dict[int, float]:
    """Per-minute traded volume of the near-the-money NIFTY options (nearest expiry, strikes
    within 100 points of the index): the volume proxy for all 5 years, since an index has
    none and futures volume exists only from late 2025. Cached; rebuilt when the store
    changes."""
    if not store.exists():
        return {}
    stamp = f"{store.stat().st_size}:{int(store.stat().st_mtime)}"
    if cache is not None and cache.exists():
        try:
            raw = json.loads(gzip.decompress(cache.read_bytes()))
            if raw.get("stamp") == stamp:
                return {int(k): float(v) for k, v in raw["vol"].items()}
        except (OSError, ValueError):
            pass
    db = sqlite3.connect(f"file:{store}?mode=ro", uri=True, timeout=30)
    try:
        out = {
            int(ts): float(v or 0)
            for ts, v in db.execute(
                "SELECT ts, SUM(v) FROM bars WHERE spot IS NOT NULL "
                "AND ABS(strike * 100 - spot) <= 10000 GROUP BY ts"
            )
        }
    finally:
        db.close()
    if cache is not None:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_bytes(
            gzip.compress(json.dumps({"stamp": stamp, "vol": out}, separators=(",", ":")).encode())
        )
    return out


def load(engine: Any, a: dt.date, b: dt.date, store: Path | None = None) -> MinerData:
    """Everything the miner reads, from the platform database and the option history."""
    from app.research import dhan_options as dh
    from app.research.dataset import load_dataset

    ds = load_dataset(engine, ("NIFTY",), a, b, with_options=False)
    store = store or dh.DB_PATH
    expiries = dh.DhanOptions(store).expiries() if store.exists() else []
    vol = option_volume(store, Path("data") / "miner" / "option_volume.json.gz")
    vix = {d: x.close for d, x in ds.vix_daily.items()}
    ud = ds.per_underlying["NIFTY"]
    daily = {d: (x.high, x.low, x.close) for d, x in ud.daily.items()}
    return build(ud.bars, expiries, vix, vol, daily, ds.vix_prior_close)


def ist_minute(d: dt.date, minute_of_day: int) -> dt.datetime:
    return dt.datetime.combine(d, dt.time(minute_of_day // 60, minute_of_day % 60), IST)
