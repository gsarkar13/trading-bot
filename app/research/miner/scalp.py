"""Scalping study (D159): do 1-minute setups pay for a 2-5 minute option trade?

Setups on the NIFTY 1-minute candles, each for calls (CE) and puts (PE), entry at the
next minute's open (all decided on completed candles):

  brk5 / brk15  close breaks the highest high (lowest low) of the last 5 / 15 candles,
                and the candle before had not
  vwapx         close crosses the day's average price (VWAP; option volume as weights,
                equal weights where it is unknown)
  big           a candle of >= 2 x the 1-minute ATR(14) with a body >= 70% of its range:
                follow it
  emapb         EMA9 above EMA21, the candle dips to EMA9 and closes above it, up (mirror)
  orb15         first close beyond the 09:15-09:29 range, after 09:30 (once a day a side)
  rev3          three closes down, then a candle closing above the last one's open
                (mirror): a short reversal

Signals from 09:20 to 15:00, at most one per setup and side every 5 minutes. Where: with
or against the VWAP and the EMA9/EMA21 trend. Context: time of day, the 1-minute ATR's
tertile (discovery period only) and VIX.

Exits (both styles the trader asked for), on the 1-minute candles, stop checked first
inside a minute, everything out at 15:10:
  small stop, small target   slS_tp1x_2m, slS_tp1x_3m, slS_tp1.5x_3m
  small stop, big target     slS_tp2x_5m, slS_tp3x_5m
  time only (stop kept)      slS_time3m, slS_time5m
with S = 5 or 8 NIFTY points. "_Nm" = out after N minutes at the latest.

Option prices, costs, periods, Level A/B rules and the day-shuffled luck check are the
other studies' (D126, D129). Limits: 1-minute candles cannot say which came first inside
a minute (the stop is assumed), and the option is read at the minute's close for a stop
or target hit; the per-second archive is the check for anything that survives.
"""

from __future__ import annotations

import datetime as dt

from app.research.miner.chain import tertiles
from app.research.miner.data import MinerData
from app.research.miner.events import SQUARE_OFF, Event
from app.research.miner.exits import Leg, Outcome
from app.strategies.chain_features import tag

FIRST, LAST = 560, 900  # 09:20 .. 15:00 (signal minute)
ORB_END = 569  # 09:29
SPACING = 5  # minutes between two events of the same setup and side
STOPS = (5.0, 8.0)
SHAPES = (  # (target as a multiple of the stop, 0 = none; time limit in minutes)
    (1.0, 2),
    (1.0, 3),
    (1.5, 3),
    (2.0, 5),
    (3.0, 5),
    (0.0, 3),
    (0.0, 5),
)


def variant_name(stop: float, tp: float, mins: int) -> str:
    s = f"sl{stop:g}"
    return f"{s}_time{mins}m" if tp == 0 else f"{s}_tp{tp:g}x_{mins}m"


VARIANTS = [variant_name(s, tp, n) for s in STOPS for tp, n in SHAPES]


def parse(variant: str) -> tuple[float, float, int]:
    """(stop points, target points or 0, minutes)."""
    sl, rest = variant.split("_", 1)
    stop = float(sl[2:])
    if rest.startswith("time"):
        return stop, 0.0, int(rest[4:-1])
    tp, mins = rest.split("_")
    return stop, float(tp[2:-1]) * stop, int(mins[:-1])


def simulate(e: Event, data: MinerData, variant: str) -> Outcome:
    """One lot's exit for a scalp variant (stop and target in NIFTY points)."""
    m = data.m
    d = e.direction
    stop_pts, tp_pts, mins = parse(variant)
    stop = e.entry - d * stop_pts
    target = e.entry + d * tp_pts if tp_pts else None
    end = data.day_end[e.day]
    deadline = e.entry_idx + mins
    mfe = mae = 0.0
    leg: Leg | None = None
    i = e.entry_idx
    while i < end:
        if m.mod[i] >= SQUARE_OFF:
            leg = Leg(i, m.o[i], "open", "15:10")
            break
        if i >= deadline:
            leg = Leg(i, m.o[i], "open", "time")
            break
        hi, lo, op = m.h[i], m.lo[i], m.o[i]
        fav, adv = (hi, lo) if d > 0 else (lo, hi)
        mfe = max(mfe, (fav - e.entry) * d / stop_pts)
        mae = min(mae, (adv - e.entry) * d / stop_pts)
        if (adv - stop) * d <= 0:  # stop first (conservative)
            leg = Leg(i, op if (op - stop) * d <= 0 else stop, "close", "stop")
            break
        if target is not None and (fav - target) * d >= 0:
            leg = Leg(i, target, "close", "target")
            break
        i += 1
    if leg is None:  # data ran out
        leg = Leg(end - 1, m.c[end - 1], "close", "end")
    r = (leg.price - e.entry) * d / stop_pts
    return Outcome(variant, (leg,), r, mfe, mae)


def _ema(prev: float | None, x: float, n: int) -> float:
    k = 2.0 / (n + 1)
    return x if prev is None else prev + k * (x - prev)


def _day_signals(data: MinerData, di: int) -> list[tuple[int, str, int, dict[str, float]]]:
    """(signal minute index, setup, direction, features) for one day."""
    m = data.m
    a, z = data.day_start[di], data.day_end[di]
    out: list[tuple[int, str, int, dict[str, float]]] = []
    ema9: float | None = None
    ema21: float | None = None
    atr: float | None = None
    pv = vv = 0.0
    orb_hi = orb_lo = None
    orb_done = {1: False, -1: False}
    last_at: dict[tuple[str, int], int] = {}
    vwaps: list[float] = []
    for i in range(a, z):
        o, h, lo, c, mod = m.o[i], m.h[i], m.lo[i], m.c[i], m.mod[i]
        w = m.vol[i] if m.vol[i] > 0 else 1.0
        pv += (h + lo + c) / 3 * w
        vv += w
        vwap = pv / vv
        vwaps.append(vwap)
        prev_c = m.c[i - 1] if i > a else o
        tr = max(h - lo, abs(h - prev_c), abs(lo - prev_c))
        atr = tr if atr is None else atr + (tr - atr) / 14
        e9_prev: float | None = ema9
        e21_prev: float | None = ema21
        ema9, ema21 = _ema(ema9, c, 9), _ema(ema21, c, 21)
        if mod <= ORB_END:
            orb_hi = h if orb_hi is None else max(orb_hi, h)
            orb_lo = lo if orb_lo is None else min(orb_lo, lo)
        if mod < FIRST or mod > LAST or i - a < 21 or atr <= 0:
            continue
        found: list[tuple[str, int]] = []
        for n, name in ((5, "brk5"), (15, "brk15")):
            if i - a > n + 1:
                hh, ll = max(m.h[i - n : i]), min(m.lo[i - n : i])
                hh0, ll0 = max(m.h[i - n - 1 : i - 1]), min(m.lo[i - n - 1 : i - 1])
                if c > hh and m.c[i - 1] <= hh0:
                    found.append((name, 1))
                if c < ll and m.c[i - 1] >= ll0:
                    found.append((name, -1))
        if len(vwaps) > 1:
            if prev_c < vwaps[-2] and c > vwap:
                found.append(("vwapx", 1))
            if prev_c > vwaps[-2] and c < vwap:
                found.append(("vwapx", -1))
        rng = h - lo
        if rng >= 2 * atr and abs(c - o) >= 0.7 * rng:
            found.append(("big", 1 if c > o else -1))
        if e9_prev is not None and e21_prev is not None:
            if ema9 > ema21 and lo <= ema9 < c and c > o:
                found.append(("emapb", 1))
            if ema9 < ema21 and h >= ema9 > c and c < o:
                found.append(("emapb", -1))
        if mod > ORB_END and orb_hi is not None and orb_lo is not None:
            if not orb_done[1] and c > orb_hi:
                orb_done[1] = True
                found.append(("orb15", 1))
            if not orb_done[-1] and c < orb_lo:
                orb_done[-1] = True
                found.append(("orb15", -1))
        if i - a >= 4:
            c3 = [m.c[j] for j in range(i - 4, i)]
            down = c3[1] < c3[0] and c3[2] < c3[1] and c3[3] < c3[2]
            up = c3[1] > c3[0] and c3[2] > c3[1] and c3[3] > c3[2]
            if down and c > m.o[i - 1] and c > o:
                found.append(("rev3", 1))
            if up and c < m.o[i - 1] and c < o:
                found.append(("rev3", -1))
        if not found or i + 1 >= z:
            continue
        feats = {"atr": atr / c * 100, "vwap": vwap, "ema9": ema9, "ema21": ema21}
        for name, d in found:
            k = (name, d)
            if i - last_at.get(k, -999) < SPACING:
                continue
            last_at[k] = i
            out.append((i, name, d, feats))
    return out


def time_bucket(mod: int) -> str:
    if mod < 600:
        return "t_0920_1000"
    if mod < 720:
        return "t_1000_1200"
    if mod < 840:
        return "t_1200_1400"
    return "t_1400_1500"


def build_events(
    data: MinerData, discovery_end: dt.date
) -> tuple[list[Event], dict[str, tuple[float, float]]]:
    m = data.m
    rows = [(di, *s) for di in range(len(data.days)) for s in _day_signals(data, di)]
    cuts: dict[str, tuple[float, float]] = {}
    c = tertiles([f["atr"] for di, _, _, _, f in rows if data.days[di] <= discovery_end])
    if c:
        cuts["atr"] = c
    events: list[Event] = []
    for di, i, name, d, f in rows:
        px = m.c[i]
        locs = (
            "vwap_with" if (px - f["vwap"]) * d > 0 else "vwap_against",
            "trend_with" if (f["ema9"] - f["ema21"]) * d > 0 else "trend_against",
        )
        ctx = [time_bucket(m.mod[i])]
        if "atr" in cuts:
            ctx.append(tag("atr", f["atr"], cuts["atr"]))
        v = data.vix_prev[di]
        ctx.append(
            "vix_na" if v is None else "vix_low" if v < 13 else "vix_mid" if v <= 18 else "vix_high"
        )
        entry = m.o[i + 1]
        events.append(
            Event(
                len(events),
                1,
                f"{name}_{'CE' if d > 0 else 'PE'}",
                d,
                di,
                i,
                i + 1,
                entry,
                entry - d * STOPS[0],
                f["atr"],
                locs,
                tuple(ctx),
                data.dte[di],
            )
        )
    return events, cuts
