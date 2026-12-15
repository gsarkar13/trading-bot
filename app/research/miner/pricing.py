"""Rupees per lot for an exit, from the real 1-minute option candles (D126).

The contract is the at-the-money strike of the weekly expiry the day belongs to, or with
`itm` that many strikes in the money (D136: deeper options lose less to time decay per
point of movement). On the
expiry day itself (Day0, D131) the expiring contract is never traded: like the live
engine, the trade is in NEXT week's contract, priced from its real candles where the
Day0 store holds them (D134: about half of all expiry days, checked against the trusted
history); an expiry day without them is not traded (None). The old Black-Scholes price
(previous close's IV held fixed) is kept only as a check of how far a formula would have
been off on those days (`formula_gap`). One lot is always today's NIFTY lot, so every
year is in the same rupees. Buys pay half the spread plus a tick of slippage, sells
receive the same less; NSE/broker charges are added from the dated charges table."""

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
    def __init__(
        self,
        data: MinerData,
        store: Any,
        charges: Any,
        extra: float,
        broker: str,
        day0: Any = None,
        itm: int = 0,
        mode: str = "option",
    ):
        self.data, self.store, self.charges = data, store, charges
        self.extra, self.broker, self.day0 = extra, broker, day0
        self.itm = itm  # strikes in the money (D136): 0 = at the money, negative = out
        # D141 diagnostics: "option" (real), "nocost" (no spread, slippage or charges),
        # "index" (the NIFTY move itself in points x lot: does the signal know direction?)
        self.mode = mode
        if mode == "nocost":
            self.extra = 0.0
        self._fee: dict[tuple[dt.date, int, int], float] = {}

    def strike(self, e: Event) -> int:
        """The traded strike: at the money, moved `itm` strikes into the money (a call's
        lower strike, a put's higher one)."""
        atm = round(e.entry / STRIKE_STEP) * STRIKE_STEP
        return int(atm - e.direction * self.itm * STRIKE_STEP)

    def is_day0(self, e: Event) -> bool:
        return self.data.expiry[e.day] == self.data.days[e.day]

    def bars(self, e: Event) -> dict[dt.datetime, Any] | None:
        exp = self.data.expiry[e.day]
        if exp is None or self.store is None:
            return None
        strike = self.strike(e)
        side = "CE" if e.direction > 0 else "PE"
        if self.is_day0(e):  # next week's contract, from the Day0 store (D134)
            nxt = self.store.expiry_for(self.data.days[e.day], True)
            if self.day0 is None or nxt is None:
                return None
            return self.day0.contract(nxt, strike, side) or None
        return self.store.contract(exp, strike, side) or None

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
        if self.mode != "option":
            return 0.0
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
        k = self.strike(e)
        at = self.data.m.ts[e.entry_idx]
        buy = bs_price(e.entry, k, years_to_expiry(at, exp), iv, RISK_FREE, call) + self.extra
        total = 0.0
        for leg in o.legs:
            t = self.data.m.ts[leg.idx]
            p_out = bs_price(leg.price, k, years_to_expiry(t, exp), iv, RISK_FREE, call)
            sell = max(0.05, p_out - self.extra)
            total += (sell - buy) * LOT - self.fees(d, buy, sell)
        return total / len(o.legs)

    def formula_gap(self, e: Event, o: Outcome, real: float | None) -> float | None:
        """Day0 only: what the old formula (next week's contract, Black-Scholes at the
        previous close's IV held fixed) would have said, minus the real candles' result."""
        d = self.data.days[e.day]
        if self.mode != "option" or real is None or self.store is None or not self.is_day0(e):
            return None  # only against real option results (Codex on PR #87)
        nxt = self.store.expiry_for(d, True)
        iv = self.store.atm_iv(self.data.m.ts[e.entry_idx])  # previous close's on Day0
        if nxt is None or iv is None:
            return None
        return self._bs(e, o, nxt, iv) - real

    def rupees(self, e: Event, o: Outcome, bars: dict[dt.datetime, Any] | None) -> float | None:
        """Net rupees per lot (averaged over the lots of a 2-lot exit), or None when the
        option candles are missing at entry or exit (so also on a Day0 without data)."""
        if self.mode == "index":
            return sum(e.direction * (leg.price - e.entry) for leg in o.legs) * LOT / len(o.legs)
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
