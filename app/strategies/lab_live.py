"""The paper strategies (DECISIONS.md D77-D80): four Backtest Lab picks, three versions
of the trader's EMA200 reversal with a 1-minute pullback entry, and the PDH/PDL reversal
(entry at the candle's close, and with the 1-minute pullback entry).

Each one runs the lab's own rule class (`app.research.lab.families`), so paper trading
executes exactly the rule that was backtested. The wrapper adds what the live engine
needs and the lab did not:
  * one rule instance per underlying (the engine feeds NIFTY and BANKNIFTY candles to the
    same plugin; the lab only ever ran NIFTY), and only the configured underlyings;
  * a warm-up length, so signals are blocked until the indicators are ready (invariant 6);
  * the EMA200 reversal runs its 15-minute and 30-minute versions side by side as ONE
    strategy (one trade per direction per day across both).
Exits are the engine's: stop and target on the index, square-off at 15:10.
"""

from __future__ import annotations

from typing import Any, ClassVar

from pydantic import BaseModel

from app.config.schema import (
    CamarillaBreakoutParams,
    Ema200PullbackAvg3Params,
    Ema200PullbackLast1Params,
    Ema200PullbackParams,
    Ema200ReversalParams,
    EmaCrossParams,
    NarrowCprParams,
    PdhPdlReversalParams,
    PdhPdlReversalPullbackParams,
    PivotR1S1Params,
)
from app.core.types import Segment
from app.research.lab import families as F
from app.research.lab.base import LabParams, LabStrategy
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

DAY = 375  # 1-minute candles in a session


class LabLive(StrategyPlugin):
    segment: ClassVar[Segment] = Segment.OPTIONS
    family_cls: ClassVar[type[LabStrategy]]
    uses_volume: ClassVar[bool] = False

    def __init__(self, params: BaseModel, config_hash: str) -> None:
        super().__init__(params, config_hash)
        self.underlyings: tuple[str, ...] = tuple(getattr(params, "underlyings", ("NIFTY",)))
        self.rules: dict[str, list[LabStrategy]] = {}

    # ------------------------------------------------------------ per strategy
    @classmethod
    def lab_params(cls, params: BaseModel) -> list[LabParams]:
        raise NotImplementedError

    @classmethod
    def warm_minutes(cls, params: BaseModel) -> int:
        return 2 * DAY  # yesterday's candle + ATR(14) on the strategy's timeframe

    # ------------------------------------------------------------ plugin API
    @classmethod
    def data_needs(cls, params: BaseModel) -> DataNeeds:
        return DataNeeds(timeframes=("1m",), needs_futures_volume=cls.uses_volume)

    @classmethod
    def warmup(cls, params: BaseModel) -> WarmupRequirement:
        return WarmupRequirement(bars={"1m": cls.warm_minutes(params)}, prior_daily_candles=1)

    def _rules(self, u: str) -> list[LabStrategy]:
        r = self.rules.get(u)
        if r is None:
            r = self.rules[u] = [
                self.family_cls(self.id, lp, self.config_hash)
                for lp in self.lab_params(self.params)
            ]
        return r

    def on_candle(self, timeframe: str, view: MarketView) -> list[Signal]:
        if timeframe != "1m" or view.underlying not in self.underlyings:
            return []
        out: list[Signal] = []
        for rule in self._rules(view.underlying):  # every rule sees every candle
            out += rule.on_candle(timeframe, view)
        return out[:1]  # 15m and 30m agreeing on the same minute is still one trade

    def exit_logic(self, position: OpenPosition, view: MarketView) -> ExitDecision:
        return ExitDecision(action="HOLD")

    def on_trade_opened(self, signal: Signal) -> None:
        for rule in self.rules.get(signal.underlying, []):
            rule.on_trade_opened(signal)


def _lp(**kw: Any) -> LabParams:
    return LabParams(**kw)


@register
class PivotR1S1(LabLive):
    id: ClassVar[str] = "pivot_r1s1_15m"
    params_model: ClassVar[type[BaseModel]] = PivotR1S1Params
    family_cls = F.Pivots

    @classmethod
    def lab_params(cls, params: BaseModel) -> list[LabParams]:
        assert isinstance(params, PivotR1S1Params)
        return [_lp(tf=params.tf, rr=params.rr, mode="r1s1")]


@register
class NarrowCpr(LabLive):
    id: ClassVar[str] = "pivot_cpr_15m"
    params_model: ClassVar[type[BaseModel]] = NarrowCprParams
    family_cls = F.Pivots

    @classmethod
    def lab_params(cls, params: BaseModel) -> list[LabParams]:
        assert isinstance(params, NarrowCprParams)
        return [_lp(tf=params.tf, rr=params.rr, mode="cpr")]


@register
class CamarillaBreakout(LabLive):
    id: ClassVar[str] = "camarilla_breakout_5m"
    params_model: ClassVar[type[BaseModel]] = CamarillaBreakoutParams
    family_cls = F.Camarilla

    @classmethod
    def lab_params(cls, params: BaseModel) -> list[LabParams]:
        assert isinstance(params, CamarillaBreakoutParams)
        return [_lp(tf=params.tf, rr=params.rr, mode="breakout")]


@register
class EmaCross(LabLive):
    id: ClassVar[str] = "ema9_21_15m"
    params_model: ClassVar[type[BaseModel]] = EmaCrossParams
    family_cls = F.MACross

    @classmethod
    def lab_params(cls, params: BaseModel) -> list[LabParams]:
        assert isinstance(params, EmaCrossParams)
        return [_lp(tf=params.tf, rr=params.rr, fast=params.fast, slow=params.slow)]

    @classmethod
    def warm_minutes(cls, params: BaseModel) -> int:
        assert isinstance(params, EmaCrossParams)
        return max(2 * DAY, 4 * params.slow * params.tf)


class Ema200Reversal(LabLive):
    """The trader's EMA200 reversal, entered at the setup candle's close. Not a paper
    strategy any more (dropped 2026-12-03, D79): kept as the base of the pullback
    versions; the lab still tests it as `ema200_rev_15m` / `ema200_rev_30m`."""

    id: ClassVar[str] = "ema200_reversal"
    params_model: ClassVar[type[BaseModel]] = Ema200ReversalParams
    family_cls = F.Ema200Reversal
    uses_volume = True

    @classmethod
    def lab_params(cls, params: BaseModel) -> list[LabParams]:
        assert isinstance(params, Ema200ReversalParams)
        return [
            _lp(
                tf=tf,
                rr=params.rr,
                ema_period=params.ema_period,
                touch_tol_atr=params.touch_tol_atr,
                vol_lookback=params.vol_lookback,
                vol_rule=params.vol_rule,
                min_range_atr=params.min_range_atr,
            )
            for tf in sorted(set(params.timeframes))
        ]

    @classmethod
    def warm_minutes(cls, params: BaseModel) -> int:
        # 2 x the EMA period on the slowest timeframe (an EMA has converged by then):
        # 200 x 30 min x 2 = 12,000 one-minute candles, about 32 trading days
        assert isinstance(params, Ema200ReversalParams)
        return 2 * params.ema_period * max(params.timeframes)


@register
class Ema200ReversalPullback(Ema200Reversal):
    """The EMA200 reversal setup, entered on a 1-minute pullback (smaller stop)."""

    id: ClassVar[str] = "ema200_reversal_1m"
    params_model: ClassVar[type[BaseModel]] = Ema200PullbackParams
    family_cls = F.Ema200ReversalPullback

    @classmethod
    def lab_params(cls, params: BaseModel) -> list[LabParams]:
        assert isinstance(params, Ema200PullbackParams)
        return [
            lp.model_copy(update={"pullback_pct": params.pullback_pct})
            for lp in super().lab_params(params)
        ]


@register
class Ema200ReversalPullbackLast1(Ema200ReversalPullback):
    """Pullback version; setup volume above the previous candle's only."""

    id: ClassVar[str] = "ema200_reversal_1m_last1"
    params_model: ClassVar[type[BaseModel]] = Ema200PullbackLast1Params


@register
class Ema200ReversalPullbackAvg3(Ema200ReversalPullback):
    """Pullback version; setup volume above the average of the previous 3 candles."""

    id: ClassVar[str] = "ema200_reversal_1m_avg3"
    params_model: ClassVar[type[BaseModel]] = Ema200PullbackAvg3Params


@register
class PdhPdlReversal(LabLive):
    """Reversal candle at yesterday's high / low, entered at the candle's close."""

    id: ClassVar[str] = "pdh_pdl_reversal_15m"
    params_model: ClassVar[type[BaseModel]] = PdhPdlReversalParams
    family_cls = F.PrevDayReversal
    uses_volume = True

    @classmethod
    def lab_params(cls, params: BaseModel) -> list[LabParams]:
        assert isinstance(params, PdhPdlReversalParams)
        return [
            _lp(
                tf=params.tf,
                rr=params.rr,
                touch_tol_atr=params.touch_tol_atr,
                vol_lookback=params.vol_lookback,
                vol_rule=params.vol_rule,
                min_range_atr=params.min_range_atr,
            )
        ]


@register
class PdhPdlReversalPullback(PdhPdlReversal):
    """The PDH/PDL reversal setup, entered on a 1-minute pullback (smaller stop)."""

    id: ClassVar[str] = "pdh_pdl_reversal_1m"
    params_model: ClassVar[type[BaseModel]] = PdhPdlReversalPullbackParams
    family_cls = F.PrevDayReversalPullback

    @classmethod
    def lab_params(cls, params: BaseModel) -> list[LabParams]:
        assert isinstance(params, PdhPdlReversalPullbackParams)
        return [
            lp.model_copy(update={"pullback_pct": params.pullback_pct})
            for lp in super().lab_params(params)
        ]
