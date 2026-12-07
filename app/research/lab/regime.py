"""Sideways-market filter for the lab (D91): any strategy, but only when the market trends.

`RegimeFilter` wraps a strategy plugin and passes its signals on only while the 15-minute
ADX(14) of the index is at least `adx_min` (the textbook "trending" reading is 20-25;
below it the market is ranging, where breakout rules mostly meet false breaks). It keeps
its own 15-minute candles and ADX from the 1-minute candles it is fed, so the wrapped
strategy is untouched and the lab can compare "with" and "without" on the same data.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import ClassVar

from pydantic import BaseModel

from app.core.types import Segment
from app.research.lab.ind import ADX
from app.strategies.base import (
    DataNeeds,
    ExitDecision,
    MarketView,
    OpenPosition,
    Signal,
    StrategyPlugin,
    WarmupRequirement,
)
from app.strategies.common import Aggregator


class _Params(BaseModel):
    adx_min: float = 20.0


class RegimeFilter(StrategyPlugin):
    id: ClassVar[str] = "regime_filter"
    segment: ClassVar[Segment] = Segment.OPTIONS
    params_model: ClassVar[type[BaseModel]] = _Params

    def __init__(self, inner: StrategyPlugin, adx_min: float = 20.0) -> None:
        super().__init__(_Params(adx_min=adx_min), inner.config_hash)
        self.inner = inner
        self.adx_min = adx_min
        self.agg = Aggregator(15)
        self.adx = ADX(14)
        self.blocked = 0  # signals held back (for the report)

    @classmethod
    def data_needs(cls, params: BaseModel) -> DataNeeds:
        return DataNeeds(timeframes=("1m",))

    @classmethod
    def warmup(cls, params: BaseModel) -> WarmupRequirement:
        return WarmupRequirement(bars={"1m": 0})

    def on_candle(self, timeframe: str, view: MarketView) -> list[Signal]:
        if timeframe == "1m":
            b15 = self.agg.add(view.bar)
            if b15 is not None:
                self.adx.update(b15)
        sigs = self.inner.on_candle(timeframe, view)
        if not sigs:
            return []
        a = self.adx.adx
        if a is None or a < self.adx_min:
            self.blocked += len(sigs)
            return []
        return [
            s.model_copy(update={"checklist": {**s.checklist, "adx15": round(a, 1)}}) for s in sigs
        ]

    def on_trade_opened(self, signal: Signal) -> None:
        self.inner.on_trade_opened(signal)

    def exit_logic(self, position: OpenPosition, view: MarketView) -> ExitDecision:
        return self.inner.exit_logic(position, view)


def filtered(make: Callable[[], StrategyPlugin], adx_min: float) -> Callable[[], StrategyPlugin]:
    return lambda: RegimeFilter(make(), adx_min)
