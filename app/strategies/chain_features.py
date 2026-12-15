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
