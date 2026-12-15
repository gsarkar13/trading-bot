"""Option-chain features, one definition for the chain study and the live strategies (D129).

A chain is the at-the-money +/- 5 strikes (50 points apart) of the nearest weekly expiry,
with OI and last price per strike: what the live recorder snaps every 30 seconds and what
the 5-year history holds per minute (restricted to the same band). IV is computed here,
from the price, by the same Black-Scholes solver the live chain uses, so both sides see
exactly the same numbers.

  pcr     put OI / call OI over the band
  dpcr    its change against the chain 30 minutes earlier
  cwrite  call OI added at ATM..ATM+100 over 30 minutes, / the earlier call OI
  pwrite  put OI added at ATM-100..ATM over 30 minutes, / the earlier put OI
  res     % distance up to the strike with the most call OI (resistance)
  sup     % distance down to the strike with the most put OI (support)
  iv      at-the-money IV (percent), average of call and put
  div     its change over 30 minutes
  skew    put IV 150 points below minus call IV 150 points above
  used    |move since the open| / the opening at-the-money straddle
  ret     % move since the open
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

from app.research.options import implied_vol, years_to_expiry

STEP = 50
BAND = 5  # strikes each side of the money


@dataclass
class Chain:
    at: dt.datetime  # when these prices were current
    expiry: dt.date
    spot: float
    calls: dict[int, tuple[float, float]] = field(default_factory=dict)  # strike -> (oi, price)
    puts: dict[int, tuple[float, float]] = field(default_factory=dict)
    expiry_day: bool = False  # taken on an expiry day: `expiry` is then next week's (D134)

    @property
    def atm(self) -> int:
        return int(round(self.spot / STEP) * STEP)

    def band(self) -> tuple[dict[int, tuple[float, float]], dict[int, tuple[float, float]]]:
        lo, hi = self.atm - BAND * STEP, self.atm + BAND * STEP
        return (
            {k: v for k, v in self.calls.items() if lo <= k <= hi},
            {k: v for k, v in self.puts.items() if lo <= k <= hi},
        )

    def iv(self, strike: int, call: bool) -> float | None:
        side = self.calls if call else self.puts
        x = side.get(strike)
        if x is None or x[1] <= 0:
            return None
        v = implied_vol(x[1], self.spot, strike, years_to_expiry(self.at, self.expiry), call)
        return None if v is None else v * 100


def _atm_iv(c: Chain) -> float | None:
    vals = [v for v in (c.iv(c.atm, True), c.iv(c.atm, False)) if v is not None]
    return sum(vals) / len(vals) if vals else None


def _oi(side: dict[int, tuple[float, float]], strikes: list[int]) -> float:
    return sum(side[k][0] for k in strikes if k in side)


def features(now: Chain, prev: Chain | None, opening: Chain | None) -> dict[str, float]:
    out: dict[str, float] = {}
    calls, puts = now.band()
    call_oi, put_oi = _oi(calls, list(calls)), _oi(puts, list(puts))
    if call_oi > 0:
        out["pcr"] = put_oi / call_oi
    k = now.atm
    up, dn = [k, k + STEP, k + 2 * STEP], [k, k - STEP, k - 2 * STEP]
    if prev is not None:
        pc_side, pp_side = prev.band()
        pc, pp = _oi(pc_side, list(pc_side)), _oi(pp_side, list(pp_side))
        if pc > 0 and "pcr" in out:
            out["dpcr"] = out["pcr"] - pp / pc
        if pc > 0:
            out["cwrite"] = (_oi(now.calls, up) - _oi(prev.calls, up)) / pc
        if pp > 0:
            out["pwrite"] = (_oi(now.puts, dn) - _oi(prev.puts, dn)) / pp
    above = [(oi, s) for s, (oi, _) in calls.items() if s >= now.spot and oi > 0]
    below = [(oi, s) for s, (oi, _) in puts.items() if s <= now.spot and oi > 0]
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
    p_iv, c_iv = now.iv(k - 3 * STEP, False), now.iv(k + 3 * STEP, True)
    if p_iv is not None and c_iv is not None:
        out["skew"] = p_iv - c_iv
    if opening is not None:
        ko = opening.atm
        ce, pe = opening.calls.get(ko), opening.puts.get(ko)
        if ce and pe and ce[1] + pe[1] > 0:
            out["used"] = abs(now.spot - opening.spot) / (ce[1] + pe[1])
        out["ret"] = (now.spot - opening.spot) / opening.spot * 100
    return out


def tag(name: str, x: float, cuts: tuple[float, float]) -> str:
    return f"{name}_{'lo' if x < cuts[0] else 'hi' if x >= cuts[1] else 'mid'}"


# ------------------------------------------------------------------ live / backtest feed
def from_point(p: object) -> Chain | None:
    """An `app.strategies.oi.ChainPoint` (recorded snapshot) as a Chain."""
    from app.strategies.oi import ChainPoint

    assert isinstance(p, ChainPoint)
    if p.expiry is None:
        return None
    return Chain(
        p.taken_at,
        p.expiry,
        p.spot,
        {int(k): (float(v), p.call_px.get(k, 0.0)) for k, v in p.call_oi.items()},
        {int(k): (float(v), p.put_px.get(k, 0.0)) for k, v in p.put_oi.items()},
        p.expiry_day,
    )


class ChainSeries:
    """Recorded chain snapshots of the nearest expiry, in time order, for one underlying.
    `at(t)` is the newest one taken at or before t, if fresh enough."""

    def __init__(self, points: list[object] | None = None) -> None:
        self._times: list[dt.datetime] = []
        self._chains: list[Chain] = []
        for p in points or []:
            self.add(p)

    def add(self, p: object) -> None:
        c = from_point(p)
        if c is None or (self._times and c.at <= self._times[-1]):
            return
        self._times.append(c.at)
        self._chains.append(c)

    def at(self, t: dt.datetime, max_age_s: float = 120.0) -> Chain | None:
        import bisect

        i = bisect.bisect_right(self._times, t) - 1
        if i < 0 or (t - self._times[i]).total_seconds() > max_age_s:
            return None
        return self._chains[i]

    def opening(self, day: dt.date, by: dt.time = dt.time(9, 20)) -> Chain | None:
        """The day's first snapshot taken from 09:16 (the first minute's close) to `by`."""
        from app.core.timeutil import to_ist

        for c in self._chains:
            t = to_ist(c.at)
            if t.date() == day and dt.time(9, 16) <= t.time() <= by:
                return c
        return None

    def __len__(self) -> int:
        return len(self._chains)


DAY_TYPES = {0: "Day0", 1: "Day4", 2: "Day3", 3: "Day2", 4: "Day1"}


def day_type(today: dt.date, expiry: dt.date, holidays: frozenset[dt.date] = frozenset()) -> str:
    """Trading days left to the weekly expiry, named as in the study (D126/D131): Day0 =
    the expiry day itself (it trades next week's contract), Day4 = 1, Day3 = 2, Day2 = 3,
    Day1 = 4 or more. Weekends and `holidays` don't count."""
    return DAY_TYPES.get(trading_days_to(today, expiry, holidays), "Day1")


def trading_days_to(today: dt.date, expiry: dt.date, holidays: frozenset[dt.date]) -> int:
    n, d = 0, today
    while d < expiry:
        d += dt.timedelta(days=1)
        if d.weekday() < 5 and d not in holidays:
            n += 1
    return n


def chain_day_type(today: dt.date, ch: Chain, holidays: frozenset[dt.date]) -> str:
    """The day type of a recorded chain: Day0 when it was taken on an expiry day (the chain
    is then next week's, D134) or when its contract is 5+ trading days away (only next
    week's can be); otherwise by the trading days left to its expiry."""
    n = trading_days_to(today, ch.expiry, holidays)
    if ch.expiry_day or n >= 5:
        return "Day0"
    return DAY_TYPES.get(n, "Day1")
