"""Rupees per lot for an exit, from the real 1-minute option candles (D126).

The contract is the at-the-money strike of the weekly expiry the day belongs to. On the
expiry day itself (Day0, D131) the expiring contract is never traded: like the live
engine, the trade is in NEXT week's contract. The history holds only the nearest
contract, so that day's trades are priced by Black-Scholes at the at-the-money IV of the
previous close (the expiring contract's own IV is distorted on its last day) and counted
as modelled. The formula is checked against the real candles on Day1 trades and its
average error per exit and direction is taken off every Day0 result (`calibrate`;
measured at about +Rs 40-160 per trade: a fixed IV misses the intraday IV fall).
One lot is always today's NIFTY lot, so every year is in the same rupees. Buys pay
half the spread plus a tick of slippage, sells receive the same less; NSE/broker
charges are added from the dated charges table."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Any

from app.research.miner.data import MinerData
from app.research.miner.events import Event
from app.research.miner.exits import Outcome

LOT = 65  # today's NIFTY lot (verified, D125)
STRIKE_STEP = 50


class Pricer:
    def __init__(self, data: MinerData, store: Any, charges: Any, extra: float, broker: str):
        self.data, self.store, self.charges = data, store, charges
        self.extra, self.broker = extra, broker
        self._fee: dict[tuple[dt.date, int, int], float] = {}
        self._iv: dict[int, float | None] = {}

    def bars(self, e: Event) -> dict[dt.datetime, Any] | None:
        exp = self.data.expiry[e.day]
        if exp is None or self.store is None or exp == self.data.days[e.day]:
            return None  # no expiry known, or Day0: next week's contract (see `modelled`)
        strike = round(e.entry / STRIKE_STEP) * STRIKE_STEP
        got = self.store.contract(exp, strike, "CE" if e.direction > 0 else "PE")
        return got or None

    def _px(self, bars: dict[dt.datetime, Any], idx: int, at: str) -> float | None:
        m = self.data.m
        for back in range(4):  # the option may not have traded that very minute
            j = idx - back
            if j < 0 or m.day[j] != m.day[idx]:
                break
            b = bars.get(m.ts[j])
            if b is not None:
                return float(b.open if (at == "open" and back == 0) else b.close)
        return None

    def fees(self, d: dt.date, buy: float, sell: float) -> float:
        # charges barely move with price: cached by day and rounded premiums
        key = (d, int(buy), int(sell))
        if key not in self._fee:
            ch = self.charges.option_round_trip(
                d,
                self.broker,
                Decimal(str(round(buy * LOT, 2))),
                Decimal(str(round(sell * LOT, 2))),
            )
            self._fee[key] = float(ch["total"])
        return self._fee[key]

    def _bs(self, e: Event, o: Outcome, exp: dt.date, iv: float) -> float:
        """Net rupees per lot with Black-Scholes prices at one fixed IV."""
        from app.research.options import RISK_FREE, bs_price, years_to_expiry

        d = self.data.days[e.day]
        call = e.direction > 0
        k = round(e.entry / STRIKE_STEP) * STRIKE_STEP
        at = self.data.m.ts[e.entry_idx]
        buy = bs_price(e.entry, k, years_to_expiry(at, exp), iv, RISK_FREE, call) + self.extra
        total = 0.0
        for leg in o.legs:
            t = self.data.m.ts[leg.idx]
            p_out = bs_price(leg.price, k, years_to_expiry(t, exp), iv, RISK_FREE, call)
            sell = max(0.05, p_out - self.extra)
            total += (sell - buy) * LOT - self.fees(d, buy, sell)
        return total / len(o.legs)

    def prev_close_iv(self, day: int) -> float | None:
        """At-the-money IV at the previous trading day's close (what Day0 is priced at)."""
        if day not in self._iv:
            iv = None
            if self.store is not None and day > 0:
                at = self.data.m.ts[self.data.day_end[day - 1] - 1]
                iv = self.store.atm_iv(at)
            self._iv[day] = iv
        return self._iv[day]

    def modelled(self, e: Event, o: Outcome) -> float | None:
        """Day0 (expiry day): next week's at-the-money option, Black-Scholes priced at the
        previous close's IV. Raw: `calibrate` then removes the formula's measured bias."""
        d = self.data.days[e.day]
        if self.store is None or self.data.expiry[e.day] != d:
            return None
        nxt = self.store.expiry_for(d, True)
        iv = self.store.atm_iv(self.data.m.ts[e.entry_idx])
        if nxt is None or iv is None:
            return None
        return self._bs(e, o, nxt, iv)

    def model_check(
        self, e: Event, o: Outcome, real: float | None, until: dt.date | None = None
    ) -> float | None:
        """Formula minus real rupees for a Day1 trade (the day most like Day0's next-week
        contract: 4+ trading days left), same contract, priced the way Day0 is. Only days up
        to `until` (the discovery period's end) count, so the correction applied to later
        periods never learns from their own outcomes."""
        exp = self.data.expiry[e.day]
        if real is None or exp is None or self.data.dte[e.day] < 4:
            return None
        if until is not None and self.data.days[e.day] > until:
            return None
        iv = self.prev_close_iv(e.day)
        if iv is None:
            return None
        return self._bs(e, o, exp, iv) - real

    def rupees(self, e: Event, o: Outcome, bars: dict[dt.datetime, Any] | None) -> float | None:
        """Net rupees per lot (averaged over the lots of a 2-lot exit), or None when the
        option candles are missing at entry or exit. Day0: modelled (see `modelled`)."""
        if self.data.expiry[e.day] == self.data.days[e.day]:
            return self.modelled(e, o)
        if bars is None:
            return None
        p_in = self._px(bars, e.entry_idx, "open")
        if p_in is None or p_in <= 0:
            return None
        buy = p_in + self.extra
        d = self.data.days[e.day]
        total = 0.0
        for leg in o.legs:
            p_out = self._px(bars, leg.idx, leg.at)
            if p_out is None:
                return None
            sell = max(0.05, p_out - self.extra)
            total += (sell - buy) * LOT - self.fees(d, buy, sell)
        return total / len(o.legs)


MIN_CHECKS = 100  # Day1 trades per exit and direction needed to trust the correction


def calibrate(
    results: list[Any], checks: dict[tuple[int, int], list[float]], data: MinerData
) -> dict[tuple[int, int], float | None]:
    """Take the formula's measured bias (per exit variant and direction) off every Day0
    result; with too few checks the Day0 result is dropped (None) instead."""
    bias = {k: (sum(v) / len(v) if len(v) >= MIN_CHECKS else None) for k, v in checks.items()}
    for r in results:
        e = r.event
        if data.expiry[e.day] != data.days[e.day]:
            continue
        for i, (rs, rr) in enumerate(r.by_variant):
            if rs is None:
                continue
            b = bias.get((i, e.direction))
            r.by_variant[i] = (None if b is None else rs - b, rr)
    return bias
