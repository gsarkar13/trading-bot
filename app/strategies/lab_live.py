"""The nine paper strategies (DECISIONS.md D77-D81): Pivot R1/S1, Narrow CPR, Camarilla
H4/L4, EMA 9/21, Supertrend (7,3), NR7, ORB 30 + ADX, Hammer/shooting star at VWAP, and the
trader's EMA200 reversal with a 1-minute pullback entry (volume above the average of 3).
Unregistered classes here (immediate-entry EMA200, the other EMA200 volume versions, the
PDH/PDL reversals) are kept as bases and for the Backtest Lab.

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
    Nr7Params,
    OrbAdxParams,
    PdhPdlReversalParams,
    PdhPdlReversalPullbackParams,
    PinBarVwapParams,
    PivotR1S1Params,
    StrP01Params,
    StrP02Params,
    StrP02PeParams,
    StrP04Params,
    SupertrendParams,
    VolEngulf5Params,
    VolEngulfParams,
)
from app.core.types import Segment
from app.research.lab import custom as C
from app.research.lab import families as F
from app.research.lab import price_action as PA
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


class Ema200ReversalPullbackLast1(Ema200ReversalPullback):
    """Pullback version; setup volume above the previous candle's only."""

    id: ClassVar[str] = "ema200_reversal_1m_last1"
    params_model: ClassVar[type[BaseModel]] = Ema200PullbackLast1Params


@register
class Ema200ReversalPullbackAvg3(Ema200ReversalPullback):
    """Pullback version; setup volume above the average of the previous 3 candles."""

    id: ClassVar[str] = "ema200_reversal_1m_avg3"
    params_model: ClassVar[type[BaseModel]] = Ema200PullbackAvg3Params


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


@register
class Supertrend(LabLive):
    id: ClassVar[str] = "supertrend_7_3_15m"
    params_model: ClassVar[type[BaseModel]] = SupertrendParams
    family_cls = F.SupertrendFlip

    @classmethod
    def lab_params(cls, params: BaseModel) -> list[LabParams]:
        assert isinstance(params, SupertrendParams)
        return [_lp(tf=params.tf, rr=params.rr, n=params.period, mult=params.mult)]


@register
class Nr7(LabLive):
    id: ClassVar[str] = "nr7_r1.5"
    params_model: ClassVar[type[BaseModel]] = Nr7Params
    family_cls = F.NRBreakout

    @classmethod
    def lab_params(cls, params: BaseModel) -> list[LabParams]:
        assert isinstance(params, Nr7Params)
        return [_lp(tf=params.tf, rr=params.rr, n=params.days)]

    @classmethod
    def warm_minutes(cls, params: BaseModel) -> int:
        assert isinstance(params, Nr7Params)
        return (params.days + 2) * DAY  # needs the last N daily ranges


@register
class OrbAdx(LabLive):
    id: ClassVar[str] = "orb30_adx"
    params_model: ClassVar[type[BaseModel]] = OrbAdxParams
    family_cls = F.OpeningRange

    @classmethod
    def lab_params(cls, params: BaseModel) -> list[LabParams]:
        assert isinstance(params, OrbAdxParams)
        return [_lp(tf=params.tf, rr=params.rr, or_min=params.or_minutes, adx_min=params.adx_min)]


@register
class PinBarVwap(LabLive):
    id: ClassVar[str] = "pinbar_vwap_15m"
    params_model: ClassVar[type[BaseModel]] = PinBarVwapParams
    family_cls = F.PinBar
    uses_volume = True  # VWAP is weighted by the future's volume

    @classmethod
    def lab_params(cls, params: BaseModel) -> list[LabParams]:
        assert isinstance(params, PinBarVwapParams)
        return [_lp(tf=params.tf, rr=params.rr, at="vwap")]

    @classmethod
    def warm_minutes(cls, params: BaseModel) -> int:
        assert isinstance(params, PinBarVwapParams)
        return max(2 * DAY, 2 * 50 * params.tf)  # the 50-EMA trend filter


class _VolEngulfBase(LabLive):
    """Engulfing candle at a level on >= 1.5x normal volume (D108; paper from D109)."""

    family_cls = PA.VolumeEngulfing
    uses_volume = True  # relative volume and VWAP come from the future's volume

    @classmethod
    def lab_params(cls, params: BaseModel) -> list[LabParams]:
        assert isinstance(params, VolEngulfParams)
        return [_lp(tf=params.tf, rr=params.rr, min_rvol=params.min_rvol)]


@register
class VolEngulf15(_VolEngulfBase):
    id: ClassVar[str] = "vol_engulf_15m"
    params_model: ClassVar[type[BaseModel]] = VolEngulfParams


@register
class VolEngulf5(_VolEngulfBase):
    id: ClassVar[str] = "vol_engulf_5m"
    params_model: ClassVar[type[BaseModel]] = VolEngulf5Params


# ------------------------------------------------------------------ the trader's own (D151)
class _Custom(LabLive):
    """The trader's STR_P strategies, run through the Lab's own classes (D150)."""

    uses_volume = True  # VWAP (and P01's volume rule)


@register
class StrP02(_Custom):
    id: ClassVar[str] = "str_p02"
    params_model: ClassVar[type[BaseModel]] = StrP02Params
    family_cls = C.StrP02

    @classmethod
    def lab_params(cls, params: BaseModel) -> list[LabParams]:
        assert isinstance(params, StrP02Params)
        return [_lp(tf=30, rr=params.rr, atr_mult=params.atr_mult, sides=params.sides)]

    @classmethod
    def warm_minutes(cls, params: BaseModel) -> int:
        return 10 * DAY  # 4H Supertrend(10) and 30m MACD(26, 9)


@register
class StrP02Pe(StrP02):
    id: ClassVar[str] = "str_p02_pe"
    params_model: ClassVar[type[BaseModel]] = StrP02PeParams


@register
class StrP04(_Custom):
    id: ClassVar[str] = "str_p04"
    params_model: ClassVar[type[BaseModel]] = StrP04Params
    family_cls = C.StrP04

    @classmethod
    def lab_params(cls, params: BaseModel) -> list[LabParams]:
        assert isinstance(params, StrP04Params)
        return [_lp(tf=30, rr=params.rr, atr_mult=params.atr_mult)]

    @classmethod
    def warm_minutes(cls, params: BaseModel) -> int:
        return 25 * DAY  # the daily EMA(21) needs 21 completed days


@register
class StrP01(_Custom):
    id: ClassVar[str] = "str_p01"
    params_model: ClassVar[type[BaseModel]] = StrP01Params
    family_cls = C.StrBBBreak

    @classmethod
    def lab_params(cls, params: BaseModel) -> list[LabParams]:
        assert isinstance(params, StrP01Params)
        return [_lp(tf=5, rr=params.rr, atr_mult=params.atr_mult, vwap=True)]

    @classmethod
    def warm_minutes(cls, params: BaseModel) -> int:
        return 6 * DAY  # 30m Bollinger(20) and ADX(14), 15m EMA(21), volume average(20)
