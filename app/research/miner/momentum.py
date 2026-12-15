"""Intraday-momentum study (D136): does the morning's move carry on?

A well-documented effect in index futures (Gao, Han, Li and Zhou, "Market intraday
momentum", 2018): the first half-hour's return predicts the rest of the day's direction,
most of all in the last hour. This study asks it of NIFTY options, with short holds as
the user prefers (signal on 15-minute slots, exits from 30 minutes up). Every 15 minutes
from 10:00 to 14:45, with what was known at the close of the minute before:

  "where" (locations)  first30  NIFTY's move 09:15 -> 09:45 (%)
                       gap      today's open against yesterday's close (%)
                       ret      move since the open (%)
  context              r30      move over the last 30 minutes (%)
                       pos      where the price sits in today's range so far (0 = low, 1 = high)
                       ppos     where yesterday closed in yesterday's range
                       + time of day, VIX, day type

Each becomes low / mid / high by its tertiles on the DISCOVERY period only. The ATM (or,
with --itm, an in-the-money) call and put are both candidates at every slot and go
through the same exits, real option prices, periods, Level A/B rules and day-shuffled
luck check as the other studies: the search finds which conditions favour which side.
"""

from __future__ import annotations

import datetime as dt

from app.research.miner.chain import tertiles
from app.research.miner.data import MinerData
from app.research.miner.events import Event, TfPoint
from app.strategies.chain_features import tag

SLOTS = tuple(range(600, 886, 15))  # 10:00 .. 14:45
FIRST_END = 584  # 09:44: the first half-hour's last minute
A_FEATURES = ("first30", "gap", "ret")
B_FEATURES = ("r30", "pos", "ppos")


def slot_features(data: MinerData, di: int, i: int) -> dict[str, float]:
    """Features at entry minute i (index of the slot minute), from minutes before i only."""
    m = data.m
    a = data.day_start[di]
    last = i - 1
    if last <= a:
        return {}
    op = m.o[a]
    f: dict[str, float] = {}
    first = next((j for j in range(a, i) if m.mod[j] >= FIRST_END), None)
    if first is not None and m.mod[first] == FIRST_END and op > 0:
        f["first30"] = (m.c[first] / op - 1) * 100
    prior = data.prior[di]
    if prior is not None and prior[2] > 0:
        f["gap"] = (op / prior[2] - 1) * 100
        rng = prior[0] - prior[1]
        if rng > 0:
            f["ppos"] = (prior[2] - prior[1]) / rng
    if op > 0:
        f["ret"] = (m.c[last] / op - 1) * 100
    back = last - 30
    if back >= a and m.c[back] > 0:
        f["r30"] = (m.c[last] / m.c[back] - 1) * 100
    hi = max(m.h[a:i])
    lo = min(m.lo[a:i])
    if hi > lo:
        f["pos"] = (m.c[last] - lo) / (hi - lo)
    return f


def build_events(
    data: MinerData, trail15: dict[int, list[TfPoint]], discovery_end: dt.date
) -> tuple[list[Event], dict[str, tuple[float, float]]]:
    m = data.m
    rows: list[tuple[int, int, int, dict[str, float]]] = []
    for di in range(len(data.days)):
        a, z = data.day_start[di], data.day_end[di]
        idx_of = {m.mod[i]: i for i in range(a, z)}
        for s in SLOTS:
            i = idx_of.get(s)
            if i is None:
                continue
            f = slot_features(data, di, i)
            if "first30" in f:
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
        ctx.append("t_1000_1200" if s < 720 else "t_1200_1345" if s < 825 else "t_1345_1445")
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
                    "mom_CE" if direction > 0 else "mom_PE",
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
