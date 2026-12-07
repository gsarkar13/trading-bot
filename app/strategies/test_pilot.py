"""Test pilot (D89): a paper-only exerciser, NOT a trading strategy.

It signals every `every_min` minutes from `first` to `last`, alternating CE and PE, with a
fixed index stop and a `rr` target, and moves the stop to breakeven at +1R. Its only job
is to push trades through the live paths every trading day (real quotes, contract
choice, liquidity checks, entry, broker-side stop, trailing, target/stop/square-off,
settlement, journal) so problems show up quickly.

The engine keeps it apart from everything real: its trades go to the `TEST` book only
(never the PAPER/REAL portfolio book, never a shadow book), with no breakers, no shared
limits, no gate, no AI advisory call, and no Telegram trade messages.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import ClassVar

from pydantic import BaseModel

from app.config.schema import PilotParams
from app.core.timeutil import to_ist
from app.core.types import Segment
from app.strategies.base import (
    DataNeeds,
    ExitDecision,
    MarketView,
    OpenPosition,
    Signal,
    StrategyPlugin,
    WarmupRequirement,
)
from app.strategies.registry import register


@register
class PilotStrategy(StrategyPlugin):
    id: ClassVar[str] = "test_pilot"
    segment: ClassVar[Segment] = Segment.OPTIONS
    params_model: ClassVar[type[BaseModel]] = PilotParams
    paper_only: ClassVar[bool] = True

    def __init__(self, params: BaseModel, config_hash: str) -> None:
        super().__init__(params, config_hash)
        self.n: dict[str, int] = {}  # signals so far today, per underlying
        self.day: dt.date | None = None

    @classmethod
    def data_needs(cls, params: BaseModel) -> DataNeeds:
        return DataNeeds(timeframes=("1m",))

    @classmethod
    def warmup(cls, params: BaseModel) -> WarmupRequirement:
        return WarmupRequirement(bars={"1m": 0})

    def on_candle(self, timeframe: str, view: MarketView) -> list[Signal]:
        p = self.params
        assert isinstance(p, PilotParams)
        if view.underlying not in p.underlyings:
            return []
        t = to_ist(view.now)  # the signal candle has just closed
        if t.date() != self.day:
            self.day, self.n = t.date(), {}
        if not p.first <= t.time() <= p.last:
            return []
        start = dt.datetime.combine(t.date(), p.first, t.tzinfo)
        mins = int((t - start).total_seconds() // 60)
        if mins % p.every_min:
            return []
        k = self.n.get(view.underlying, 0)
        self.n[view.underlying] = k + 1
        long = k % 2 == 0
        px = view.bar.close
        stop = px - p.stop_points if long else px + p.stop_points
        tgt = px + p.stop_points * p.rr if long else px - p.stop_points * p.rr
        return [
            Signal(
                strategy_id=self.id,
                underlying=view.underlying,
                direction="LONG_CE" if long else "LONG_PE",
                at=view.now,
                reference_price=Decimal(str(round(px, 2))),
                stop_underlying=Decimal(str(round(stop, 2))),
                target_underlying=Decimal(str(round(tgt, 2))),
                checklist={"test_pilot": f"signal {k + 1} today (not a strategy)"},
                config_hash=self.config_hash,
            )
        ]

    def exit_logic(self, position: OpenPosition, view: MarketView) -> ExitDecision:
        """Stop to breakeven once the index is 1R in profit (exercises trailing)."""
        r = position.initial_risk
        if r <= 0:
            return ExitDecision(action="HOLD")
        long = position.direction == "LONG_CE"
        move = view.bar.close - position.entry_underlying
        gain = move if long else -move
        be = position.entry_underlying
        already = position.stop >= be if long else position.stop <= be
        if gain >= r and not already:
            return ExitDecision(
                action="TRAIL", new_stop_underlying=Decimal(str(round(be, 2))), reason="breakeven"
            )
        return ExitDecision(action="HOLD")
