"""Volatility-timing study (D135): buy options only when they are cheap.

An option buyer loses about Rs 100-125 a trade to spread, time decay and charges (the
chain and candle studies, D127-D134). The one thing that pays a buyer back is the index
moving MORE than the option price assumed. So at every 15-minute slot (09:45 .. 14:30)
this study compares the at-the-money implied volatility (what the option price assumes,
from the chain one minute earlier, next week's chain on an expiry day) with how much
NIFTY has really been moving:

  "where" (locations)  vrp5    IV / realised volatility of the last 5 trading days
                       vrp20   IV / realised volatility of the last 20 trading days
                       ivr20   IV / average 09:45 IV of the last 20 trading days
  context              vrpt    IV / realised volatility today so far
                       used    how much of the opening straddle's move is used up
                       ret     index move since the open
                       + time of day, VIX, day type

Each becomes low / mid / high by its tertiles on the DISCOVERY period only. Three ways to
buy at every slot: the ATM call, the ATM put (both with all the usual exits) and the
STRADDLE (call + put together, no stop, out after 30/60/120/240 minutes or at 15:10):
the pure volatility trade, which wins when NIFTY moves far in either direction. All go
through the same real option prices, periods, Level A/B rules and day-shuffled luck
check as the other studies.
"""

from __future__ import annotations

import datetime as dt
import math

from app.research.miner.chain import LOOKBACK, OPEN_MOD, SLOTS, tertiles
from app.research.miner.data import MinerData
from app.research.miner.events import Event, TfPoint
from app.strategies.chain_features import Chain, features, tag

A_FEATURES = ("vrp5", "vrp20", "ivr20")
B_FEATURES = ("vrpt", "used", "ret")
YEAR_MIN = 375 * 252  # trading minutes a year, to annualise 1-minute returns
FAR = 1e6  # a stop so far away that only the time exit applies (straddle legs)
STRADDLE = "vol_STRADDLE"


def day_sumsq(data: MinerData) -> list[tuple[float, int]]:
    """(sum of squared 1-minute log returns, count) of each day, within the day only."""
    m = data.m
    out = []
    for di in range(len(data.days)):
        a, z = data.day_start[di], data.day_end[di]
        s, n = 0.0, 0
        for i in range(a + 1, z):
            if m.c[i - 1] > 0 and m.c[i] > 0:
                r = math.log(m.c[i] / m.c[i - 1])
                s += r * r
                n += 1
        out.append((s, n))
    return out


def realised(sq: list[tuple[float, int]], di: int, days: int) -> float | None:
    """Annualised realised volatility (%) of the `days` trading days before day di."""
    if di < days:
        return None
    s = sum(x for x, _ in sq[di - days : di])
    n = sum(k for _, k in sq[di - days : di])
    return math.sqrt(s / n * YEAR_MIN) * 100 if n > 30 else None


def build_events(
    data: MinerData,
    snaps: dict[tuple[int, int], Chain],
    trail15: dict[int, list[TfPoint]],
    discovery_end: dt.date,
) -> tuple[list[Event], dict[str, tuple[float, float]]]:
    """Call, put and straddle at every slot, tagged by IV against realised volatility;
    also the tertile cut points (from discovery)."""
    m = data.m
    sq = day_sumsq(data)
    first_iv: dict[int, float] = {}  # day -> ATM IV at 09:44
    for di in range(len(data.days)):
        first = snaps.get((di, SLOTS[0] - 1))
        if first is not None:
            iv0 = features(first, None, None).get("iv")
            if iv0 is not None:
                first_iv[di] = iv0
    rows: list[tuple[int, int, int, dict[str, float]]] = []
    for di in range(len(data.days)):
        a, z = data.day_start[di], data.day_end[di]
        idx_of = {m.mod[i]: i for i in range(a, z)}
        opening = snaps.get((di, OPEN_MOD))
        rv5, rv20 = realised(sq, di, 5), realised(sq, di, 20)
        past = [first_iv[d] for d in range(max(0, di - 20), di) if d in first_iv]
        for s in SLOTS:
            now = snaps.get((di, s - 1))
            i = idx_of.get(s)
            if now is None or i is None:
                continue
            cf = features(now, snaps.get((di, s - 1 - LOOKBACK)), opening)
            iv = cf.get("iv")
            if iv is None:
                continue
            f: dict[str, float] = {}
            if rv5:
                f["vrp5"] = iv / rv5
            if rv20:
                f["vrp20"] = iv / rv20
            if len(past) >= 10:
                f["ivr20"] = iv / (sum(past) / len(past))
            ss, n = 0.0, 0
            for j in range(a + 1, i):
                if m.c[j - 1] > 0 and m.c[j] > 0:
                    r = math.log(m.c[j] / m.c[j - 1])
                    ss += r * r
                    n += 1
            if n >= 15 and ss > 0:
                f["vrpt"] = iv / (math.sqrt(ss / n * YEAR_MIN) * 100)
            for k in ("used", "ret"):
                if k in cf:
                    f[k] = cf[k]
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
        for pattern, direction, stop in (
            ("vol_CE", 1, entry - risk),
            ("vol_PE", -1, entry + risk),
            (STRADDLE, 0, entry - FAR),  # direction 0: its own luck-shuffle class
        ):
            events.append(
                Event(
                    len(events),
                    15,
                    pattern,
                    direction,
                    di,
                    i - 1,
                    i,
                    entry,
                    stop,
                    atr,
                    locs,
                    tuple(ctx),
                    data.dte[di],
                )
            )
    return events, cuts


def straddle_legs(e: Event) -> tuple[Event, Event]:
    """The straddle's call and put, each with no effective stop (time exits only)."""
    ce = Event(
        e.id, e.tf, "vol_CE", 1, e.day, e.signal, e.entry_idx, e.entry, e.entry - FAR, e.atr,
        e.locations, e.context, e.dte,
    )  # fmt: skip
    pe = Event(
        e.id, e.tf, "vol_PE", -1, e.day, e.signal, e.entry_idx, e.entry, e.entry + FAR, e.atr,
        e.locations, e.context, e.dte,
    )  # fmt: skip
    return ce, pe
