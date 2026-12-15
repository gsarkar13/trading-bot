"""Breadth and heavyweight lead-lag study (D138): do the 50 stocks tell NIFTY's next move?

NIFTY is a weighted sum of 50 stocks. Two documented short-term effects follow from that:
the biggest stocks often move a minute or two before the index catches up (lead-lag), and
broad participation (most stocks rising, not just a few) makes a move more likely to
continue. Every 5 minutes from 09:30 to 14:45, with closes up to the minute before:

  "where" (locations)  adv15   share of the 50 stocks up over the last 15 minutes
                       advday  share up since their own first minute today
                       lead5   average 5-minute move of the 10 heaviest stocks minus
                               NIFTY's 5-minute move (%): heavyweights ahead of the index
  context              lead15  the same over 15 minutes
                       disp    spread (standard deviation) of the 50 stocks' 15-minute moves
                       r15     NIFTY's own 15-minute move (%)
                       + time of day, VIX, day type

Only stocks that were NIFTY 50 members that day count (dated membership, D138).
Tertile cuts from the DISCOVERY period only. ATM (or --itm) call and put at every slot,
5-minute candles for the trailing exits, stop max(10 points, 2 x the 5-minute ATR); the
same real option prices, periods, Level A/B rules and day-shuffled luck check as the
other studies. Needs data/stocks_1m.db (`stocks_import`); it ends 8 Apr 2026.
"""

from __future__ import annotations

import datetime as dt
import math
from array import array

from app.research.miner.chain import tertiles
from app.research.miner.data import MinerData
from app.research.miner.events import Event, TfPoint
from app.research.stocks import HEAVY, member
from app.strategies.chain_features import tag

SLOTS = tuple(range(570, 886, 5))  # 09:30 .. 14:45
A_FEATURES = ("adv15", "advday", "lead5")
B_FEATURES = ("lead15", "disp", "r15")
MIN_STOCKS = 30


def _ret(px: array[float], a: int, b: int) -> float | None:
    if px[a] <= 0 or px[b] <= 0:
        return None
    return (px[b] / px[a] - 1) * 100


def day_firsts(data: MinerData, stocks: dict[str, array[float]], di: int) -> dict[str, int | None]:
    """Each stock's first minute with a price on day di; only stocks that were NIFTY 50
    members that day (others None), so the basket never knows the future."""
    a, z = data.day_start[di], data.day_end[di]
    d = data.days[di]
    return {
        s: (next((j for j in range(a, z) if px[j] > 0), None) if member(s, d) else None)
        for s, px in stocks.items()
    }


def slot_features(
    data: MinerData,
    stocks: dict[str, array[float]],
    di: int,
    i: int,
    firsts: dict[str, int | None] | None = None,
) -> dict[str, float]:
    """Features at entry minute i from minutes before i only."""
    m = data.m
    a = data.day_start[di]
    last = i - 1
    if last - 15 < a:
        return {}
    f: dict[str, float] = {}
    r15s: list[float] = []
    up15 = upday = n = 0
    firsts = firsts if firsts is not None else day_firsts(data, stocks, di)
    for sym, px in stocks.items():
        first = firsts.get(sym)
        if first is None or first >= i:
            continue  # not a member that day, or no price yet
        r = _ret(px, last - 15, last)
        if r is None:
            continue
        n += 1
        r15s.append(r)
        up15 += r > 0
        upday += px[last] > px[first]
    if n < MIN_STOCKS:
        return {}
    f["adv15"] = up15 / n
    f["advday"] = upday / n
    mean = sum(r15s) / n
    f["disp"] = math.sqrt(sum((x - mean) ** 2 for x in r15s) / n)
    idx5 = (m.c[last] / m.c[last - 5] - 1) * 100 if m.c[last - 5] > 0 else None
    idx15 = (m.c[last] / m.c[last - 15] - 1) * 100 if m.c[last - 15] > 0 else None
    if idx15 is not None:
        f["r15"] = idx15
    for span, key, ref in ((5, "lead5", idx5), (15, "lead15", idx15)):
        hs = [_ret(stocks[h], last - span, last) for h in HEAVY if h in stocks]
        hv = [x for x in hs if x is not None]
        if ref is not None and len(hv) >= 6:
            f[key] = sum(hv) / len(hv) - ref
    return f


def build_events(
    data: MinerData,
    stocks: dict[str, array[float]],
    trail5: dict[int, list[TfPoint]],
    discovery_end: dt.date,
) -> tuple[list[Event], dict[str, tuple[float, float]]]:
    m = data.m
    rows: list[tuple[int, int, int, dict[str, float]]] = []
    for di in range(len(data.days)):
        a, z = data.day_start[di], data.day_end[di]
        idx_of = {m.mod[i]: i for i in range(a, z)}
        firsts = day_firsts(data, stocks, di)
        if sum(v is not None for v in firsts.values()) < MIN_STOCKS:
            continue
        for s in SLOTS:
            i = idx_of.get(s)
            if i is None:
                continue
            f = slot_features(data, stocks, di, i, firsts)
            if "adv15" in f:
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
        pts = [p for p in trail5.get(di, []) if p.end < i]
        if not pts or pts[-1].atr <= 0:
            continue
        atr = pts[-1].atr
        locs = tuple(tag(n, f[n], cuts[n]) for n in A_FEATURES if n in f and n in cuts)
        ctx = [tag(n, f[n], cuts[n]) for n in B_FEATURES if n in f and n in cuts]
        ctx.append("t_0930_1100" if s < 660 else "t_1100_1300" if s < 780 else "t_1300_1445")
        v = data.vix_prev[di]
        ctx.append(
            "vix_na" if v is None else "vix_low" if v < 13 else "vix_mid" if v <= 18 else "vix_high"
        )
        entry = m.o[i]
        risk = max(10.0, 2 * atr)
        for direction in (1, -1):
            events.append(
                Event(
                    len(events),
                    5,
                    "breadth_CE" if direction > 0 else "breadth_PE",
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
