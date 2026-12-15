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

Each number becomes low / mid / high by its tertiles, measured on the DISCOVERY period
only. Entries go through the same exits, real option prices, periods, Level A/B rules
and day-shuffled luck check as the candle miner.
"""

from __future__ import annotations

import datetime as dt
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from app.research.miner.data import MinerData
from app.research.miner.events import Event, TfPoint

SLOTS = tuple(range(585, 871, 15))  # 09:45 .. 14:30
LOOKBACK = 30
OPEN_MOD = 555
STEP = 50
A_FEATURES = ("pcr", "dpcr", "cwrite", "pwrite", "res", "sup")
B_FEATURES = ("iv", "div", "skew", "used", "ret")


@dataclass
class Snap:
    spot: float
    ce: dict[int, tuple[float, float, float]] = field(default_factory=dict)  # oi, iv, price
    pe: dict[int, tuple[float, float, float]] = field(default_factory=dict)


def load_snaps(store: Path, data: MinerData) -> dict[tuple[int, int], Snap]:
    """(day index, minute of day) -> chain snapshot, for the minutes the features need."""
    from app.research.dhan_options import ist_epoch

    need = sorted({OPEN_MOD} | {s - 1 for s in SLOTS} | {s - 1 - LOOKBACK for s in SLOTS})
    out: dict[tuple[int, int], Snap] = {}
    db = sqlite3.connect(f"file:{store}?mode=ro", uri=True, timeout=30)
    try:
        for di, d in enumerate(data.days):
            ts = {ist_epoch(d, dt.time(m // 60, m % 60)): m for m in need}
            marks = ",".join("?" * len(ts))
            for strike, ot, t, c, oi, iv, spot in db.execute(
                f"SELECT strike, ot, ts, c, oi, iv, spot FROM bars WHERE ts IN ({marks})",  # noqa: S608
                list(ts),
            ):
                if spot is None:
                    continue
                key = (di, ts[t])
                snap = out.get(key)
                if snap is None:
                    snap = out[key] = Snap(spot / 100)
                side = snap.ce if ot == 0 else snap.pe
                side[int(strike)] = (float(oi or 0), float(iv or 0), (c or 0) / 100)
    finally:
        db.close()
    return out


def _atm(spot: float) -> int:
    return int(round(spot / STEP) * STEP)


def _near(side: dict[int, tuple[float, float, float]], strikes: list[int]) -> float:
    return sum(side[k][0] for k in strikes if k in side)


def _atm_iv(s: Snap) -> float | None:
    k = _atm(s.spot)
    vals = [x[1] for x in (s.ce.get(k), s.pe.get(k)) if x and x[1] > 0]
    return sum(vals) / len(vals) if vals else None


def features(now: Snap, prev: Snap | None, opening: Snap | None) -> dict[str, float]:
    out: dict[str, float] = {}
    call_oi, put_oi = sum(x[0] for x in now.ce.values()), sum(x[0] for x in now.pe.values())
    if call_oi > 0:
        out["pcr"] = put_oi / call_oi
    k = _atm(now.spot)
    up = [k, k + STEP, k + 2 * STEP]
    dn = [k, k - STEP, k - 2 * STEP]
    if prev is not None:
        pc, pp = sum(x[0] for x in prev.ce.values()), sum(x[0] for x in prev.pe.values())
        if pc > 0 and "pcr" in out:
            out["dpcr"] = out["pcr"] - pp / pc
        if pc > 0:
            out["cwrite"] = (_near(now.ce, up) - _near(prev.ce, up)) / pc
        if pp > 0:
            out["pwrite"] = (_near(now.pe, dn) - _near(prev.pe, dn)) / pp
    above = [(oi, s) for s, (oi, _, _) in now.ce.items() if s >= now.spot]
    below = [(oi, s) for s, (oi, _, _) in now.pe.items() if s <= now.spot]
    if above:
        out["res"] = (max(above)[1] - now.spot) / now.spot * 100
    if below:
        out["sup"] = (now.spot - max(below)[1]) / now.spot * 100
    iv = _atm_iv(now)
    if iv is not None:
        out["iv"] = iv
        piv = _atm_iv(prev) if prev is not None else None
        if piv is not None:
            out["div"] = iv - piv
    put_w, call_w = now.pe.get(k - 3 * STEP), now.ce.get(k + 3 * STEP)
    if put_w and call_w and put_w[1] > 0 and call_w[1] > 0:
        out["skew"] = put_w[1] - call_w[1]
    if opening is not None:
        ko = _atm(opening.spot)
        ce, pe = opening.ce.get(ko), opening.pe.get(ko)
        if ce and pe and ce[2] + pe[2] > 0:
            out["used"] = abs(now.spot - opening.spot) / (ce[2] + pe[2])
        out["ret"] = (now.spot - opening.spot) / opening.spot * 100
    return out


def tertiles(values: list[float]) -> tuple[float, float] | None:
    if len(values) < 30:
        return None
    v = sorted(values)
    return v[len(v) // 3], v[2 * len(v) // 3]


def tag(name: str, x: float, cuts: tuple[float, float]) -> str:
    return f"{name}_{'lo' if x < cuts[0] else 'hi' if x >= cuts[1] else 'mid'}"


def build_events(
    data: MinerData,
    snaps: dict[tuple[int, int], Snap],
    trail15: dict[int, list[TfPoint]],
    discovery_end: dt.date,
) -> list[Event]:
    """Both an ATM call and an ATM put at every slot, tagged by the chain one minute before."""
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
    return events
