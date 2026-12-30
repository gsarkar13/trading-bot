"""Base class for the strategy lab's rule strategies (NIFTY options, intraday).

Every lab strategy is an ordinary `StrategyPlugin`, so it runs through the platform's
own backtester (`app.research.backtest.simulate`) with the same fill rules, time guards
(entries 09:30-14:45, square-off 15:10), risk limits and modelled option P&L after
charges as everything else. A subclass only writes its entry rule in `on_tf_bar`.

What the base keeps for every strategy:
  * candles of the strategy's timeframe (1/3/5/15 minutes, session-aligned, completed
    candles only: no look-ahead)
  * the day: open, running high/low, VWAP (futures volume; equal-weighted when a minute
    has none), opening ranges of 5/15/30/60 minutes, first 5- and 15-minute candles
  * yesterday's daily candle (`prior`) and the day before (`prior2`)
  * ATR(14) on the strategy's timeframe, for stops and buffers; each candle's `volume`
    is the near-month future's volume over the candle (an index has no volume)
  * at most one trade per direction per day (rules re-trigger otherwise)
Stops come from the rule; the target is `rr` x risk. Risk under 5 index points or over
3 x ATR is skipped (noise / unaffordable), and so is anything before the ATR is ready.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Any, ClassVar, Literal

from pydantic import BaseModel, ConfigDict

from app.core.timeutil import to_ist
from app.core.types import Segment
from app.data.bars import Bar
from app.indicators.core import ATR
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

Dir = Literal["LONG_CE", "LONG_PE"]
OPEN = dt.time(9, 15)


class LabParams(BaseModel):
    """Free-form settings of one lab strategy (each family reads what it needs)."""

    model_config = ConfigDict(extra="allow", frozen=True)
    tf: int = 5
    rr: float = 2.0


@dataclass
class Day:
    date: dt.date
    open: float
    high: float
    low: float
    pv: float = 0.0
    vol: float = 0.0
    minutes: int = 0
    ranges: dict[int, tuple[float, float]] = field(default_factory=dict)  # OR by minutes
    first5: Bar | None = None
    first15: Bar | None = None

    @property
    def vwap(self) -> float | None:
        return self.pv / self.vol if self.vol > 0 else None


@dataclass(frozen=True)
class Entry:
    direction: Dir
    stop: float
    note: dict[str, Any] = field(default_factory=dict)
    target: float | None = None  # a fixed index target; None = rr x risk from the entry


class LabStrategy(StrategyPlugin):
    id: ClassVar[str] = "lab"
    segment: ClassVar[Segment] = Segment.OPTIONS
    params_model: ClassVar[type[BaseModel]] = LabParams
    family: ClassVar[str] = ""
    one_per_direction_per_day: ClassVar[bool] = True
    max_atr_risk_mult: ClassVar[float | None] = 3.0
    use_default_target: ClassVar[bool] = True

    def __init__(self, sid: str, params: LabParams, config_hash: str = "lab") -> None:
        super().__init__(params, config_hash)
        self.sid = sid
        self.p: LabParams = params
        self.tf = int(params.tf)
        self.rr = float(params.rr)
        self.agg = Aggregator(self.tf) if self.tf > 1 else None
        self.atr = ATR(14, 1)
        self.atr_n = 0
        self.day: Day | None = None
        self.prior: Bar | None = None
        self.prior2: Bar | None = None
        self.last_prior_date: dt.date | None = None
        self.taken: set[str] = set()
        self.bars_today: list[Bar] = []
        self.setup()

    # ---------------------------------------------------------------- to override
    def setup(self) -> None:
        """Create the family's indicators."""

    def on_tf_bar(self, b: Bar) -> Entry | None:
        """Called on each completed candle of the strategy's timeframe."""
        raise NotImplementedError

    def detect(self, b: Bar) -> Entry | None:
        """Rules that split setup and entry (`PullbackEntry`): the setup on a completed
        candle of the strategy's timeframe, or None."""
        return None

    def on_1m(self, b: Bar) -> Entry | None:
        """Called on every 1-minute candle BEFORE that minute's timeframe candle (if one
        completes), for rules that time their entry on the 1-minute chart."""
        return None

    # ---------------------------------------------------------------- plugin API
    @classmethod
    def data_needs(cls, params: BaseModel) -> DataNeeds:
        return DataNeeds(timeframes=("1m",))

    @classmethod
    def warmup(cls, params: BaseModel) -> WarmupRequirement:
        return WarmupRequirement(bars={"1m": 0})

    def exit_logic(self, position: OpenPosition, view: MarketView) -> ExitDecision:
        return ExitDecision(action="HOLD")

    def on_trade_opened(self, signal: Signal) -> None:
        self.taken.add(signal.direction)

    def on_candle(self, timeframe: str, view: MarketView) -> list[Signal]:
        if timeframe != "1m":
            return []
        b = view.bar
        t = to_ist(b.ts)
        d = t.date()
        if self.day is None or self.day.date != d:
            if view.prior_day is not None and view.prior_day.ts != (
                self.prior.ts if self.prior else None
            ):
                self.prior2, self.prior = self.prior, view.prior_day
            self.day = Day(d, b.open, b.high, b.low)
            self.taken = set()
            self.bars_today = []
        day = self.day
        day.high, day.low = max(day.high, b.high), min(day.low, b.low)
        # futures volume; before futures candles exist, the near-the-money options' volume
        # where the backtest supplies it (D145)
        fut = view.futures_bar
        vol = fut.volume if fut is not None else view.option_volume or 0
        tp = (b.high + b.low + b.close) / 3
        w = float(vol) if vol else 1.0  # no futures volume this minute: equal weight
        day.pv += tp * w
        day.vol += w
        day.minutes += 1
        for m in (5, 15, 30, 60):
            if day.minutes <= m:
                lo, hi = day.ranges.get(m, (b.low, b.high))
                day.ranges[m] = (min(lo, b.low), max(hi, b.high))
        # the strategy's candles carry that volume (an index has none)
        fb = replace(b, volume=int(vol))
        tb = fb if self.agg is None else self.agg.add(fb)
        if day.minutes == 5:
            day.first5 = Bar(
                b.ts - dt.timedelta(minutes=4),
                day.open,
                day.ranges[5][1],
                day.ranges[5][0],
                b.close,
            )
        if day.minutes == 15:
            day.first15 = Bar(
                b.ts - dt.timedelta(minutes=14),
                day.open,
                day.ranges[15][1],
                day.ranges[15][0],
                b.close,
            )
        e = self.on_1m(fb)
        if tb is not None:
            self.atr.update(tb)
            self.atr_n += 1
            self.bars_today.append(tb)
            e = self.on_tf_bar(tb) or e
        if e is None or self.atr_n < 15 or self.atr.value is None:
            return []
        if self.one_per_direction_per_day and e.direction in self.taken:
            return []
        risk = abs(b.close - e.stop)
        long = e.direction == "LONG_CE"
        if (long and e.stop >= b.close) or (not long and e.stop <= b.close):
            return []
        if risk < 5 or (
            self.max_atr_risk_mult is not None and risk > self.max_atr_risk_mult * self.atr.value
        ):
            return []
        target: float | None = (
            (b.close + self.rr * risk if long else b.close - self.rr * risk)
            if self.use_default_target
            else None
        )
        if e.target is not None:
            if (long and e.target <= b.close) or (not long and e.target >= b.close):
                return []
            target = e.target
        return [
            Signal(
                strategy_id=self.sid,
                underlying=view.underlying,
                direction=e.direction,
                at=view.now,
                reference_price=Decimal(str(round(b.close, 2))),
                stop_underlying=Decimal(str(round(e.stop, 2))),
                target_underlying=None if target is None else Decimal(str(round(target, 2))),
                checklist={"family": self.family, "tf": self.tf, **e.note},
                config_hash=self.config_hash,
            )
        ]

    # ---------------------------------------------------------------- helpers
    @property
    def a(self) -> float:
        return float(self.atr.value or 0.0)

    def time(self, b: Bar) -> dt.time:
        """IST time at which candle `b` closed."""
        return (to_ist(b.ts) + dt.timedelta(minutes=self.tf)).time()

    def prev(self, k: int = 1) -> Bar | None:
        return self.bars_today[-1 - k] if len(self.bars_today) > k else None
