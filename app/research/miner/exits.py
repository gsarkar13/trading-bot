"""Exits for an event, on the 1-minute candles (D126).

Fixed targets (1R/2R/3R) are kept only for comparison; the real candidates are trailing
exits, where the chart decides the reward:
  swing  after +1R, the stop follows the low (high for PE) of the last completed candle
  ema20  after +1R, exit when a candle closes back through its 20 EMA
  atr    chandelier: stop = best price since entry - 2.5 x ATR, from the start
  vwap   after +1R, exit when a candle closes back through the day's average price
Each trailing exit also runs in a 2-lot form: book one lot at 1R, 1.5R or 2R, move the
stop to entry, trail the other lot. timeNN = out after NN minutes (stop still active),
for signals whose edge, if any, is short-lived (option chain, D128). Stops are checked
before targets inside a minute, and everything is out at 15:10."""

from __future__ import annotations

from dataclasses import dataclass

from app.research.miner.data import MinerData
from app.research.miner.events import SQUARE_OFF, Event, TfPoint

TRAILS = ("swing", "ema20", "atr", "vwap")
FIXED = (1.0, 2.0, 3.0)
HALF_AT = (1.0, 1.5, 2.0)
TIMED = (30, 60, 120, 240)


def variants() -> list[str]:
    out = [f"fixed{x:g}R" for x in FIXED]
    out += list(TRAILS)
    out += [f"{t}+half{k:g}R" for t in TRAILS for k in HALF_AT]
    out += [f"time{n}" for n in TIMED]
    return out


VARIANTS = variants()


@dataclass(slots=True)
class Leg:
    """One lot's exit: minute index, index price, how the option price is read
    ('close' of that minute for a stop/target hit, 'open' for a decision taken on a
    completed candle or at 15:10), and why."""

    idx: int
    price: float
    at: str
    why: str


@dataclass(slots=True)
class Outcome:
    variant: str
    legs: tuple[Leg, ...]  # one leg (1 lot) or two (2 lots)
    r: float  # index points in R, averaged over the lots
    mfe_r: float
    mae_r: float


def simulate(e: Event, data: MinerData, points: list[TfPoint], variant: str) -> Outcome:
    m = data.m
    d = e.direction
    risk = e.risk
    end = data.day_end[e.day]
    fixed = target2 = None
    trail = None
    deadline = end + 1
    if variant.startswith("time"):
        deadline = e.entry_idx + int(variant[4:])
    elif variant.startswith("fixed"):
        fixed = e.entry + d * float(variant[5:-1]) * risk
    elif "+half" in variant:
        trail, k = variant.split("+half")
        target2 = e.entry + d * float(k[:-1]) * risk
    else:
        trail = variant
    stop = e.stop
    best = e.entry
    mfe = mae = 0.0
    active = trail == "atr"
    legs: list[Leg] = []
    two = target2 is not None
    pi = 0
    while pi < len(points) and points[pi].end < e.entry_idx:
        pi += 1
    i = e.entry_idx
    while i < end:
        mod = m.mod[i]
        if mod >= SQUARE_OFF:
            legs += [Leg(i, m.o[i], "open", "15:10")] * (2 - len(legs) if two else 1)
            break
        if i >= deadline:
            legs.append(Leg(i, m.o[i], "open", "time"))
            break
        hi, lo, op = m.h[i], m.lo[i], m.o[i]
        fav, adv = (hi, lo) if d > 0 else (lo, hi)
        mfe = max(mfe, (fav - e.entry) * d / risk)
        mae = min(mae, (adv - e.entry) * d / risk)
        # stop first (conservative)
        if (adv - stop) * d <= 0:
            px = op if (op - stop) * d <= 0 else stop
            legs += [Leg(i, px, "close", "stop")] * (2 - len(legs) if two else 1)
            break
        if fixed is not None and (fav - fixed) * d >= 0:
            legs.append(Leg(i, fixed, "close", "target"))
            break
        if target2 is not None and len(legs) == 0 and (fav - target2) * d >= 0:
            legs.append(Leg(i, target2, "close", "book half"))
            stop = e.entry if (e.entry - stop) * d > 0 else stop
            active = True
        best = max(best, fav) if d > 0 else min(best, fav)
        if not active and mfe >= 1.0:
            active = True
        # trailing updates on completed candles of the event's timeframe
        while pi < len(points) and points[pi].end <= i:
            p = points[pi]
            pi += 1
            if p.end != i or trail is None or not active:
                continue
            if trail == "swing":
                lvl = (p.lo - 0.1 * p.atr) if d > 0 else (p.h + 0.1 * p.atr)
                stop = max(stop, lvl) if d > 0 else min(stop, lvl)
            elif trail == "atr":
                lvl = best - d * 2.5 * p.atr
                stop = max(stop, lvl) if d > 0 else min(stop, lvl)
            elif trail in ("ema20", "vwap"):
                ref = p.ema20 if trail == "ema20" else p.vwap
                if (p.c - ref) * d < 0 and i + 1 < end:
                    legs += [Leg(i + 1, m.o[i + 1], "open", trail)] * (2 - len(legs) if two else 1)
                    i = end
                    break
        else:
            i += 1
            continue
        break
    if not legs or (two and len(legs) < 2):  # data ran out: out at the last minute
        last = end - 1
        legs += [Leg(last, m.c[last], "close", "end")] * ((2 - len(legs)) if two else 1)
    r = sum((leg.price - e.entry) * d for leg in legs) / len(legs) / risk
    return Outcome(variant, tuple(legs), r, mfe, mae)
