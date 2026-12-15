"""Option-chain study (D128): what the chain says before a move, tested like the candle miner.

Every 15 minutes from 09:45 to 14:30 the at-the-money call and put are both candidates.
What the chain looked like one minute earlier (a completed candle, so nothing looks
ahead) is described by:

  OI ("where")   pcr          put OI / call OI over the 42 stored strikes
                 dpcr         change of that over 30 minutes
                 cwrite       call OI added near the money (ATM..ATM+100) in 30 minutes
                 pwrite       put OI added near the money (ATM-100..ATM) in 30 minutes
                 res          distance up to the strike with the most call OI (resistance)
                 sup          distance down to the strike with the most put OI (support)
  IV / price     iv           at-the-money implied volatility
  ("context")    div          its change over 30 minutes
                 skew         put IV 150 points below minus call IV 150 points above
                 used         how much of the opening straddle's implied move is used up
                 ret          index move since the open
                 + time of day, VIX, gap

The numbers themselves come from `app.strategies.chain_features` (D129): the same
ATM +/- 5 strike band and the same IV solver the live strategies use. Each becomes
low / mid / high by its tertiles, measured on the DISCOVERY period only. Entries go
through the same exits, real option prices, periods, Level A/B rules and day-shuffled
luck check as the candle miner.
"""

from __future__ import annotations

import datetime as dt
import sqlite3
from pathlib import Path

from app.research.miner.data import MinerData
from app.research.miner.events import Event, TfPoint
from app.strategies.chain_features import Chain, features, tag

SLOTS = tuple(range(585, 871, 15))  # 09:45 .. 14:30
LOOKBACK = 30
OPEN_MOD = 555
A_FEATURES = ("pcr", "dpcr", "cwrite", "pwrite", "res", "sup")
B_FEATURES = ("iv", "div", "skew", "used", "ret")


def load_snaps(
    store: Path, data: MinerData, day0: Path | None = None
) -> dict[tuple[int, int], Chain]:
    """(day index, minute of day) -> the chain as it stood at the CLOSE of that minute, for
    the minutes the features need: the nearest weekly expiry, as the history holds it,
    except on an expiry day (Day0, D134): then NEXT week's chain from the Day0 store, the
    contract the engine trades that day; an expiry day without it has no chain (no entries)."""
    from app.core.timeutil import IST
    from app.research.dhan_options import ist_epoch

    need = sorted({OPEN_MOD} | {s - 1 for s in SLOTS} | {s - 1 - LOOKBACK for s in SLOTS})
    out: dict[tuple[int, int], Chain] = {}
    db = sqlite3.connect(f"file:{store}?mode=ro", uri=True, timeout=30)
    d0db = None
    held: dict[str, str] = {}
    if day0 is not None and day0.exists():
        d0db = sqlite3.connect(f"file:{day0}?mode=ro", uri=True, timeout=30)
        held = {d: e for d, e in d0db.execute("SELECT day, expiry FROM days")}
    try:
        for di, d in enumerate(data.days):
            exp = data.expiry[di]
            if exp is None:
                continue
            src = db
            if exp == d:  # Day0
                if d0db is None or d.isoformat() not in held:
                    continue
                src, exp = d0db, dt.date.fromisoformat(held[d.isoformat()])
            ts = {ist_epoch(d, dt.time(m // 60, m % 60)): m for m in need}
            marks = ",".join("?" * len(ts))
            for strike, ot, t, c, oi, spot in src.execute(
                f"SELECT strike, ot, ts, c, oi, spot FROM bars WHERE ts IN ({marks})",  # noqa: S608
                list(ts),
            ):
                if spot is None:
                    continue
                m = ts[t]
                key = (di, m)
                ch = out.get(key)
                if ch is None:
                    close = dt.datetime.combine(d, dt.time(m // 60, m % 60), IST)
                    ch = out[key] = Chain(close + dt.timedelta(minutes=1), exp, spot / 100)
                side = ch.calls if ot == 0 else ch.puts
                side[int(strike)] = (float(oi or 0), (c or 0) / 100)
    finally:
        db.close()
        if d0db is not None:
            d0db.close()
    return out


def tertiles(values: list[float]) -> tuple[float, float] | None:
    if len(values) < 30:
        return None
    v = sorted(values)
    return v[len(v) // 3], v[2 * len(v) // 3]


def build_events(
    data: MinerData,
    snaps: dict[tuple[int, int], Chain],
    trail15: dict[int, list[TfPoint]],
    discovery_end: dt.date,
) -> tuple[list[Event], dict[str, tuple[float, float]]]:
    """Both an ATM call and an ATM put at every slot, tagged by the chain one minute before;
    also the tertile cut points (from discovery), which the live strategies reuse."""
    m = data.m
    rows: list[tuple[int, int, int, dict[str, float]]] = []  # day, slot, entry index, features
    for di in range(len(data.days)):
        a, z = data.day_start[di], data.day_end[di]
        idx_of = {m.mod[i]: i for i in range(a, z)}
        opening = snaps.get((di, OPEN_MOD))
        for s in SLOTS:
            now = snaps.get((di, s - 1))
            i = idx_of.get(s)
            if now is None or i is None:
                continue
            f = features(now, snaps.get((di, s - 1 - LOOKBACK)), opening)
            rows.append((di, s, i, f))
    cuts: dict[str, tuple[float, float]] = {}
    for name in A_FEATURES + B_FEATURES:
        c = tertiles(
            [f[name] for di, _, _, f in rows if name in f and data.days[di] <= discovery_end]
        )
        if c:
            cuts[name] = c
    events: list[Event] = []
    for di, s, i, f in rows:
        pts = [p for p in trail15.get(di, []) if p.end < i]
        if not pts or pts[-1].atr <= 0:
            continue
        atr = pts[-1].atr
        locs = tuple(tag(n, f[n], cuts[n]) for n in A_FEATURES if n in f and n in cuts)
        ctx = [tag(n, f[n], cuts[n]) for n in B_FEATURES if n in f and n in cuts]
        ctx.append("t_0945_1100" if s < 660 else "t_1100_1300" if s < 780 else "t_1300_1430")
        v = data.vix_prev[di]
        ctx.append(
            "vix_na" if v is None else "vix_low" if v < 13 else "vix_mid" if v <= 18 else "vix_high"
        )
        entry = m.o[i]
        risk = max(10.0, atr)
        for direction in (1, -1):
            events.append(
                Event(
                    len(events),
                    15,
                    "chain_CE" if direction > 0 else "chain_PE",
                    direction,
                    di,
                    i - 1,
                    i,
                    entry,
                    entry - direction * risk,
                    atr,
                    locs,
                    tuple(ctx),
                    data.dte[di],
                )
            )
    return events, cuts
