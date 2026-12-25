"""Typed configuration schema.

Everything tunable lives here, with the defaults the trader chose (brief section 22).
Secrets are NOT part of this schema: they live in `.env` / the encrypted vault and are
loaded separately (see `app.config.secrets`), so they never enter config hashes, logs or
the database.

Times are IST wall-clock times; the trading calendar is in `config/calendar/`.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.core.types import InstanceRole, Mode, Segment
from app.strategies.seed import seed_row

Pct = Annotated[float, Field(ge=0, le=100)]
PosInt = Annotated[int, Field(gt=0)]
NonNegFloat = Annotated[float, Field(ge=0)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# --------------------------------------------------------------------------- host / instance
class InstanceConfig(_Strict):
    instance_id: Annotated[str, Field(pattern=r"^[A-Z0-9]{2,4}$")] = Field(
        default="LAP1",
        description="Short upper-case id (2-4 chars). Embedded in every order tag (invariant 5).",
    )
    instance_role: InstanceRole = InstanceRole.RESEARCH
    host_label: str = "laptop"
    registered_static_ip: str | None = Field(
        default=None, description="IPv4 registered with the brokers. None on the laptop."
    )
    ip_check_services: tuple[str, ...] = (
        "https://checkip.amazonaws.com",
        "https://api.ipify.org",
    )
    ip_recheck_minutes: PosInt = 10
    max_clock_drift_ms: PosInt = 500
    ntp_server: str = "pool.ntp.org"
    ntp_fallback_servers: tuple[str, ...] = Field(
        # 169.254.169.123 = Amazon Time Sync, reachable only on AWS (Lightsail uses it)
        default=("169.254.169.123", "time.google.com", "time.cloudflare.com", "time.aws.com"),
        description="Asked in turn when the main NTP server doesn't answer (UDP can drop).",
    )
    clock_check_seconds: PosInt = Field(
        default=60, description="How often the clock drift is measured (one tiny UDP packet)."
    )


# --------------------------------------------------------------------------- capital / risk
class SegmentAllocation(_Strict):
    enabled: bool = False
    options_inr: Decimal = Decimal("30000")
    stock_inr: Decimal = Decimal("20000")


class LossLimit(_Strict):
    pct_of_capital: Pct
    inr: Decimal | None = Field(
        default=None, description="If set, the tighter of this and the % limit applies."
    )


class RiskConfig(_Strict):
    capital_inr: Decimal = Decimal("50000")
    # Underlyings that paper/real trading may open positions in (enforced from Phase 2).
    # Backtests still study every underlying a strategy lists. BANKNIFTY is research-only
    # at this capital: 1 ATM lot (~Rs 42,000) exceeds the premium cap (DECISIONS.md D50).
    tradable_underlyings: tuple[str, ...] = ("NIFTY",)
    segment_allocation: SegmentAllocation = SegmentAllocation()
    daily_loss: LossLimit = LossLimit(pct_of_capital=3)
    weekly_loss: LossLimit = LossLimit(pct_of_capital=8)
    monthly_loss: LossLimit = LossLimit(pct_of_capital=12)
    max_trades_per_day: PosInt = 3
    max_consecutive_losses: PosInt = 3
    # Decided by the trader 2026-11-27 after the Phase 0 estimate (DECISIONS.md D12).
    risk_per_trade_inr: Decimal = Decimal("1000")
    max_lots: PosInt = 1
    max_concurrent_positions: PosInt = 1
    # Portfolio book: "one" open position per underlying across ALL strategies (the
    # brief's default, section 9.2), or "one_per_strategy": each strategy may hold its own
    # position on the same underlying (the trader's multi-strategy plan, D81). Either way
    # max_concurrent_positions, the daily trade count and the loss limits are shared;
    # with "one_per_strategy" the same-candle SUPERSEDED rule and the cooldown after an
    # exit apply per strategy.
    positions_per_underlying: Literal["one", "one_per_strategy"] = "one"
    max_premium_pct_of_capital: Pct = 40
    # Most premium ONE strategy may have tied up in the portfolio book (D96), % of capital
    # (a strategy's own `capital_pct` overrides it). Default = the account-wide premium cap;
    # config/default.yaml sets 20% (₹2 lakh x 20% = ₹40,000).
    strategy_capital_pct: Pct = 40
    cooldown_minutes_after_exit: Annotated[int, Field(ge=0)] = 10
    # Cumulative stop for the book (D149): realized + open loss since the book started
    # (or since the last typed reset). Tripped, it blocks new entries until a reset; it
    # never resets by itself. None = off.
    max_total_loss_inr: Decimal | None = None
    max_backstop_loss_multiple_of_risk: NonNegFloat = Field(
        default=1.5,
        description=(
            "Proposed in ARCHITECTURE.md: skip a trade if the broker-side backstop SL would "
            "lose more than this multiple of risk_per_trade."
        ),
    )


class TimeGuards(_Strict):
    no_entry_start: dt.time = dt.time(9, 15)
    no_entry_end: dt.time = dt.time(9, 30)
    last_entry: dt.time = dt.time(14, 45)
    square_off: dt.time = dt.time(15, 10)
    session_open: dt.time = dt.time(9, 15)
    session_close: dt.time = dt.time(15, 30)

    @model_validator(mode="after")
    def _order(self) -> TimeGuards:
        if not (
            self.session_open
            <= self.no_entry_start
            <= self.no_entry_end
            < self.last_entry
            < self.square_off
            < self.session_close
        ):
            raise ValueError("time guards are out of order")
        return self


class FreshnessGuards(_Strict):
    """Invariant 6: fail closed on stale or bad inputs."""

    max_tick_age_s: NonNegFloat = 5
    max_chain_age_s: NonNegFloat = 90
    candle_close_grace_s: NonNegFloat = 2


class RateLimits(_Strict):
    order_ops_per_second: Annotated[float, Field(gt=0, lt=10)] = 4
    # Flattrade Pi v2 docs ("Order API Rate Limit", read 2026-11-30): 10/s and 40/min
    order_ops_per_minute: Annotated[int, Field(gt=0, le=40)] = 40
    data_requests_per_second: Annotated[float, Field(gt=0)] = 3
    data_requests_per_minute: PosInt = 45


class ExecutionMechanics(_Strict):
    protect_fill_within_s: NonNegFloat = 3
    # Entry = a "smart market" limit (D93): ask + the larger of these two buffers, re-priced
    # every second up to 5 times, given up only past 3% above the first limit. NSE does not
    # accept plain market orders from algos (they become limits with price protection).
    entry_buffer_ticks: Annotated[int, Field(ge=0)] = 2
    entry_buffer_pct: Pct = 0.3
    exit_buffer_ticks: Annotated[int, Field(ge=0)] = 2
    reprice_after_s: NonNegFloat = 1
    max_reprices: Annotated[int, Field(ge=0)] = 5
    max_slippage_pct: Pct = 3
    gap_chase_after_s: NonNegFloat = 3
    gap_chase_step_ticks: PosInt = 4
    gap_chase_max_attempts: PosInt = 8
    flatten_max_attempts: PosInt = 10
    unmanaged_action: Literal["protect", "flatten"] = "protect"
    foreign_instance_check_s: PosInt = 60


class ModesConfig(_Strict):
    global_ceiling: Mode = Mode.PAPER
    # Strategies `golive --enable` switches to LIVE (D149); the rest stay as they are.
    live_strategies: tuple[str, ...] = ()
    # D156: sides a live strategy may take with real money; the other side stays PAPER
    # (a strategy not listed may take both). Values: CE (calls), PE (puts).
    live_sides: dict[str, tuple[Literal["CE", "PE"], ...]] = Field(default_factory=dict)
    semi_task_protective_stop_timeout_s: PosInt = 120
    semi_skip_mute_minutes: PosInt = 30


# --------------------------------------------------------------------------- options mechanics
class ContractSelection(_Strict):
    strike_mode: Literal["ATM", "ITM_1", "delta_target"] = "ATM"
    delta_target: Annotated[float, Field(gt=0, lt=1)] = 0.5
    nifty_expiry_day: Literal["skip", "next_weekly"] = "next_weekly"
    max_spread_pct: Pct = 1.5
    min_depth_lots: PosInt = 2
    # Backstop = broker-side SL-LMT on premium, wider than the strategy stop (section 9.2).
    # "delta": entry - (strategy stop distance x delta x multiple). "pct": entry x (1 - pct).
    # Default is delta: a fixed 35% backstop on a Rs 120 NIFTY ATM premium would risk
    # ~Rs 2,700 per lot, far beyond the risk budget (ARCHITECTURE.md section 7).
    backstop_mode: Literal["delta", "pct"] = "delta"
    backstop_delta_multiple: Annotated[float, Field(ge=1)] = 1.5
    backstop_sl_pct_of_premium: Pct = 35


# --------------------------------------------------------------------------- strategies
class TrendFilter(_Strict):
    timeframe_min: Literal[15] = 15
    ema_period: PosInt = 200
    strict_hammer: bool = False
    strict_n_bars: PosInt = 3


class Ema200HammerParams(_Strict):
    underlyings: tuple[str, ...] = ("NIFTY", "BANKNIFTY")
    trend: TrendFilter = TrendFilter()
    ema_period_1m: PosInt = 200
    warmup_multiple: Annotated[float, Field(ge=1)] = 3
    tol_mode: Literal["points", "atr"] = "atr"
    tol_value: NonNegFloat = 0.25
    atr_period: PosInt = 14
    min_range_atr: NonNegFloat = 0.8
    lower_wick_to_body_min: NonNegFloat = 2.0
    opposite_wick_to_range_max: Annotated[float, Field(ge=0, le=1)] = 0.25
    rvol_source: Literal["futures", "option"] = "futures"
    rvol_mode: Literal["sma20", "time_of_day"] = "sma20"
    rvol_lookback: PosInt = 20
    rvol_threshold: NonNegFloat = 2.0
    futures_roll_days_before_expiry: Annotated[int, Field(ge=0)] = 3
    oi_filter_enabled: bool = True
    chain_interval_s: PosInt = 30
    chain_n_strikes: PosInt = 5
    oi_window_min: PosInt = 15
    oi_strikes_each_side: PosInt = 3
    oi_unknown_policy: Literal["block", "pass_flagged"] = "block"
    stop_buffer_points: NonNegFloat = 5
    target_mode: Literal["rr", "trail"] = "rr"
    target_rr: Annotated[float, Field(gt=0)] = 2.0


class PdhPdlParams(_Strict):
    underlyings: tuple[str, ...] = ("NIFTY", "BANKNIFTY")
    buffer_mode: Literal["points", "atr"] = "atr"
    buffer_value: NonNegFloat = 0.25
    atr_period: PosInt = 14
    max_trades_per_direction_per_day: Literal[1] = 1
    trend_filter_enabled: bool = False
    trend: TrendFilter = TrendFilter()
    stop_mode: Literal["candle", "atr", "tighter_of_both"] = "tighter_of_both"
    stop_buffer_points: NonNegFloat = 5
    stop_atr_k: NonNegFloat = 1.5
    target_mode: Literal["rr", "trail"] = "rr"
    target_rr: Annotated[float, Field(gt=0)] = 2.0


# The five paper strategies chosen from the Backtest Lab (DECISIONS.md D77). The rules
# are the lab's own classes (`app.research.lab.families`), so paper trading runs exactly
# what was backtested. NIFTY only: the lab tested nothing else (and D50).
class PivotR1S1Params(_Strict):
    underlyings: tuple[str, ...] = ("NIFTY",)
    tf: Literal[5, 15] = 15
    rr: Annotated[float, Field(gt=0)] = 2.0


class NarrowCprParams(_Strict):
    underlyings: tuple[str, ...] = ("NIFTY",)
    tf: Literal[5, 15] = 15
    rr: Annotated[float, Field(gt=0)] = 2.0


class CamarillaBreakoutParams(_Strict):
    underlyings: tuple[str, ...] = ("NIFTY",)
    tf: Literal[5, 15] = 5
    rr: Annotated[float, Field(gt=0)] = 1.5


class EmaCrossParams(_Strict):
    underlyings: tuple[str, ...] = ("NIFTY",)
    tf: Literal[5, 15] = 15
    rr: Annotated[float, Field(gt=0)] = 2.0
    fast: PosInt = 9
    slow: PosInt = 21


class Ema200ReversalParams(_Strict):
    """Trader's rule (2026-12-03): on 15- or 30-minute candles, price touches that
    timeframe's 200 EMA and prints a reversal candle (hammer / shooting star, engulfing,
    morning / evening star, piercing / dark cloud), on volume higher than the candles
    before it."""

    underlyings: tuple[str, ...] = ("NIFTY",)
    timeframes: tuple[Literal[15, 30], ...] = (15, 30)
    rr: Annotated[float, Field(gt=0)] = 2.0
    ema_period: PosInt = 200
    touch_tol_atr: NonNegFloat = 0.25  # "touch" = within this x ATR of the EMA
    vol_lookback: PosInt = 3  # compared with this many previous candles
    vol_rule: Literal["above_each", "above_average"] = "above_each"
    min_range_atr: NonNegFloat = 0.5  # hammer / star: candle range >= this x ATR


class Ema200PullbackParams(Ema200ReversalParams):
    """Trader's refinement (2026-12-03): the same 15m/30m setup, entered on a 1-minute
    pullback into the setup candle for a smaller stop; target = the original target."""

    pullback_pct: Annotated[float, Field(gt=0, lt=1)] = 0.3


class Ema200PullbackLast1Params(Ema200PullbackParams):
    """Same, but the setup candle's volume only has to beat the candle before it."""

    vol_lookback: PosInt = 1


class Ema200PullbackAvg3Params(Ema200PullbackParams):
    """Same, but the setup candle's volume has to beat the AVERAGE of the last 3."""

    vol_rule: Literal["above_each", "above_average"] = "above_average"


class PdhPdlReversalParams(_Strict):
    """Trader's request (2026-12-03): a 15-minute reversal candle at yesterday's high or
    low (touching the line or poking through it and closing back inside), on volume
    above the average of the previous 3 candles. Entry at the candle's close."""

    underlyings: tuple[str, ...] = ("NIFTY",)
    tf: Literal[5, 15] = 15
    rr: Annotated[float, Field(gt=0)] = 2.0
    touch_tol_atr: NonNegFloat = 0.25
    vol_lookback: PosInt = 3
    vol_rule: Literal["above_each", "above_average"] = "above_average"
    min_range_atr: NonNegFloat = 0.5


class PdhPdlReversalPullbackParams(PdhPdlReversalParams):
    """Same setup, entered on a 1-minute pullback into the setup candle."""

    pullback_pct: Annotated[float, Field(gt=0, lt=1)] = 0.3


class SupertrendParams(_Strict):
    """Supertrend direction change; stop at the Supertrend line (Backtest Lab pick)."""

    underlyings: tuple[str, ...] = ("NIFTY",)
    tf: Literal[5, 15] = 15
    rr: Annotated[float, Field(gt=0)] = 2.0
    period: PosInt = 7
    mult: Annotated[float, Field(gt=0)] = 3.0


class StrP02Params(_Strict):
    """The trader's STR_P02 (D150, D151): 4H Supertrend + 30m MACD + VWAP, 1 x 30m ATR."""

    underlyings: tuple[str, ...] = ("NIFTY",)
    rr: Annotated[float, Field(gt=0)] = 4.0
    atr_mult: Annotated[float, Field(gt=0)] = 1.0
    sides: Literal["both", "puts"] = "both"


class StrP02PeParams(StrP02Params):
    """STR_P02, puts only (D151)."""

    sides: Literal["both", "puts"] = "puts"


class StrP04Params(_Strict):
    """The trader's STR_P04 (D150, D151): daily EMA9/21 + 1H Supertrend flip + VWAP."""

    underlyings: tuple[str, ...] = ("NIFTY",)
    rr: Annotated[float, Field(gt=0)] = 4.0
    atr_mult: Annotated[float, Field(gt=0)] = 1.0


class StrP01Params(_Strict):
    """The trader's STR_P01 (D150, D151): 30m BB breakout + ADX + 15m EMA/volume/VWAP."""

    underlyings: tuple[str, ...] = ("NIFTY",)
    rr: Annotated[float, Field(gt=0)] = 2.0
    atr_mult: Annotated[float, Field(gt=0)] = 1.5


class Nr7Params(_Strict):
    """Yesterday was the narrowest range of 7 days: trade its breakout (Lab pick)."""

    underlyings: tuple[str, ...] = ("NIFTY",)
    tf: Literal[5, 15] = 5
    rr: Annotated[float, Field(gt=0)] = 1.5
    days: PosInt = 7


class OrbAdxParams(_Strict):
    """Opening-range breakout, only when ADX(14) shows a trend (Lab pick)."""

    underlyings: tuple[str, ...] = ("NIFTY",)
    tf: Literal[5, 15] = 5
    rr: Annotated[float, Field(gt=0)] = 2.0
    or_minutes: Literal[5, 15, 30, 60] = 30
    adx_min: NonNegFloat = 20


class PinBarVwapParams(_Strict):
    """Hammer / shooting star rejecting VWAP, with the 50-EMA (trader's pick)."""

    underlyings: tuple[str, ...] = ("NIFTY",)
    tf: Literal[5, 15] = 15
    rr: Annotated[float, Field(gt=0)] = 2.0


class VolEngulfParams(_Strict):
    """Engulfing at PDH/PDL, VWAP or the 15-min range on >= `min_rvol` x volume (D108-D109)."""

    underlyings: tuple[str, ...] = ("NIFTY",)
    tf: Literal[5, 15] = 15
    rr: Annotated[float, Field(gt=0)] = 2.0
    min_rvol: Annotated[float, Field(gt=0)] = 1.5


class VolEngulf5Params(VolEngulfParams):
    tf: Literal[5, 15] = 5


# D129/D130: the option-chain study's cut points (tertiles over 2021-11..2024-06, the ATM
# +/- 5 band, IV solved from prices); the live strategies reuse them unchanged.
CHAIN_CUTS: dict[str, tuple[float, float]] = {
    "pcr": (0.802866, 0.934339),
    "dpcr": (-0.031039, 0.034864),
    "cwrite": (0.004138, 0.027138),
    "pwrite": (0.006639, 0.028646),
    "res": (0.326936, 0.692259),
    "sup": (0.309042, 0.578326),
    "iv": (13.876982, 19.764129),
    "div": (-0.235259, 0.062794),
    "skew": (0.913225, 2.568494),
    "used": (0.166047, 0.396965),
    "ret": (-0.163754, 0.162693),
}


class ChainSignalParams(_Strict):
    """Option-chain setup from the study (D130): at a 15-minute slot, buy the ATM option
    when the chain shows both tags (low/mid/high by `cuts`)."""

    underlyings: tuple[str, ...] = ("NIFTY",)
    side: Literal["CE", "PE"] = "CE"
    when: tuple[str, ...] = ("skew_hi",)  # every tag must hold, e.g. ("res_hi", "skew_hi")
    exit: str = "swing"  # fixedXR | swing | vwap | atr | timeN (as in the study)
    days: tuple[str, ...] = ("Day1", "Day2", "Day3", "Day4")
    first: dt.time = dt.time(9, 45)
    last: dt.time = dt.time(14, 30)
    every_min: PosInt = 15
    min_risk_points: Annotated[float, Field(gt=0)] = 10.0
    atr_mult: Annotated[float, Field(gt=0)] = 1.0
    max_chain_age_s: PosInt = 120
    # D158: opening-range regime gate. None = no gate (every existing setup keeps its
    # behaviour). Set it and the day is skipped unless the 09:15-09:44 range is at least
    # this percentage of the day's open: the chain setups only pay on days that move.
    min_opening_range_pct: Annotated[float, Field(gt=0)] | None = None
    cuts: dict[str, tuple[float, float]] = Field(default_factory=lambda: dict(CHAIN_CUTS))
    # 2-lot setups (D131) run as two 1-lot strategies on the same signal: one also books
    # at `target_r` x risk, the other moves its stop to entry at `breakeven_at_r` x risk
    target_r: Annotated[float, Field(gt=0)] | None = None
    breakeven_at_r: Annotated[float, Field(gt=0)] | None = None


class ChainSkewResCeParams(ChainSignalParams):
    when: tuple[str, ...] = ("res_hi", "skew_hi")
    exit: str = "fixed3R"
    days: tuple[str, ...] = ("Day2", "Day3", "Day4")


class ChainSkewCwriteCeParams(ChainSignalParams):
    when: tuple[str, ...] = ("cwrite_lo", "skew_hi")
    exit: str = "swing"
    days: tuple[str, ...] = ("Day1", "Day2", "Day3", "Day4")


class ChainSkewCwriteCeOrParams(ChainSkewCwriteCeParams):
    """D158: `chain_skew_cwrite_ce` with the opening-range gate, for the paper gate.

    Same entry, same swing trail; the day is skipped unless the 09:15-09:44 range is at
    least 0.45% of the open. 5 years: 288 -> 161 trades, 55.6% -> 60.9% win, PF 2.01 ->
    2.32, Rs 435 -> 654/trade, median trade +166 -> +420. The threshold came from the
    STR_P04 study and was not re-tuned here; it is call-side only (the put mirror got
    worse, so this gate is not applied to any PE setup)."""

    min_opening_range_pct: Annotated[float, Field(gt=0)] | None = 0.45


class ChainCwrite2LotBookParams(ChainSignalParams):
    """Lot 1 of the study's 2-lot setup (vwap+half2R): out at 2R or on the average-price
    exit, whichever comes first."""

    when: tuple[str, ...] = ("cwrite_lo", "skew_hi")
    exit: str = "vwap"
    target_r: Annotated[float, Field(gt=0)] | None = 2.0
    days: tuple[str, ...] = ("Day1", "Day2", "Day3", "Day4")


class ChainCwrite2LotTrailParams(ChainSignalParams):
    """Lot 2: same entry and exit, but at 2R its stop moves to the entry price and it rides."""

    when: tuple[str, ...] = ("cwrite_lo", "skew_hi")
    exit: str = "vwap"
    breakeven_at_r: Annotated[float, Field(gt=0)] | None = 2.0
    days: tuple[str, ...] = ("Day1", "Day2", "Day3", "Day4")


class ChainScoreParams(ChainSignalParams):
    """Combined chain score (D144): buy the ATM call at a 15-minute slot when the sum of the
    study's tag weights (chain features, time of day, VIX, day type) reaches the discovery
    period's top `top`%. Weights, score cut-offs and the chain features' cuts come from the
    study's model file (`mine --score` writes reports/miner/score_model.json)."""

    when: tuple[str, ...] = ()
    # D148: with the real 2021-22 VIX the survivor is the top 5% with the ATR trail
    exit: str = "atr"
    days: tuple[str, ...] = ("Day0", "Day1", "Day2", "Day3", "Day4")
    model_file: str = "config/models/chain_score.json"
    top: Literal[5, 10, 20] = 5


class ChainScore2LotBookParams(ChainScoreParams):
    """2-lot form, lot 1 (the study's atr+half2R, D148): also books at 2R."""

    target_r: Annotated[float, Field(gt=0)] | None = 2.0


class ChainScore2LotTrailParams(ChainScoreParams):
    """2-lot form, lot 2: at 2R its stop moves to the entry price and it rides (D148)."""

    breakeven_at_r: Annotated[float, Field(gt=0)] | None = 2.0


# Params model for each implemented strategy id. Placeholders have none.
class PilotParams(_Strict):
    """Test pilot (D89): paper-only exerciser, not a strategy."""

    underlyings: tuple[str, ...] = ("NIFTY",)
    every_min: PosInt = 30
    first: dt.time = dt.time(9, 45)
    last: dt.time = dt.time(14, 30)
    stop_points: Annotated[float, Field(gt=0)] = 20.0
    rr: Annotated[float, Field(gt=0)] = 1.5


STRATEGY_PARAMS: dict[str, type[BaseModel]] = {
    "ema200_hammer_rvol_oi": Ema200HammerParams,
    "pdh_pdl_breakout": PdhPdlParams,
    "pivot_r1s1_15m": PivotR1S1Params,
    "pivot_cpr_15m": NarrowCprParams,
    "camarilla_breakout_5m": CamarillaBreakoutParams,
    "ema9_21_15m": EmaCrossParams,
    "ema200_reversal_1m_avg3": Ema200PullbackAvg3Params,
    "supertrend_7_3_15m": SupertrendParams,
    "nr7_r1.5": Nr7Params,
    "orb30_adx": OrbAdxParams,
    "pinbar_vwap_15m": PinBarVwapParams,
    "test_pilot": PilotParams,
    "vol_engulf_15m": VolEngulfParams,
    "vol_engulf_5m": VolEngulf5Params,
    "chain_skew_res_ce": ChainSkewResCeParams,
    "chain_skew_cwrite_ce": ChainSkewCwriteCeParams,
    "chain_skew_cwrite_ce_or": ChainSkewCwriteCeOrParams,
    "chain_cwrite_2lot_book": ChainCwrite2LotBookParams,
    "chain_cwrite_2lot_trail": ChainCwrite2LotTrailParams,
    "chain_score_ce": ChainScoreParams,
    "chain_score_2lot_book": ChainScore2LotBookParams,
    "chain_score_2lot_trail": ChainScore2LotTrailParams,
    "str_p02": StrP02Params,
    "str_p02_pe": StrP02PeParams,
    "str_p04": StrP04Params,
    "str_p01": StrP01Params,
}


class StrategyEntry(_Strict):
    """One config block per strategy. `params` is validated by the plugin's own schema."""

    id: str
    active: bool = False
    requested_mode: Mode = Mode.PAPER
    allow_semi: bool = False
    semi_fallback: bool = False
    capital_pct: Pct | None = None  # overrides risk.strategy_capital_pct for this one (D96)
    params: dict[str, object] = Field(default_factory=dict)


# --------------------------------------------------------------------------- gates
class GateThresholds(_Strict):
    """Phase 3 gate (brief section 21). Editable by the trader."""

    min_paper_trades: PosInt = 40
    min_weeks: PosInt = 4
    require_positive_expectancy: bool = True
    require_beats_baseline: bool = True
    max_drawdown_pct_of_capital: Pct = 12
    max_invariant_violations: Annotated[int, Field(ge=0)] = 0
    max_reconciliation_mismatches: Annotated[int, Field(ge=0)] = 0


# --------------------------------------------------------------------------- providers
Capability = Literal[
    "historical_candles", "live_ticks", "option_chain", "instrument_master", "execution"
]


class RoutingConfig(_Strict):
    """Which provider serves which capability. First entry is primary; the rest are failover."""

    # market data (D102): the first broker logged in today serves ticks, history, quotes
    # and the chain (`live_ticks` decides; the other two lists are kept for reference)
    historical_candles: tuple[str, ...] = ("flattrade", "fyers")
    live_ticks: tuple[str, ...] = ("flattrade", "fyers")
    option_chain: tuple[str, ...] = ("flattrade", "fyers")
    instrument_master: tuple[str, ...] = ("fyers", "flattrade")
    execution: tuple[str, ...] = ("flattrade",)


class AISlot(_Strict):
    provider: Literal["gemini", "anthropic", "openai", "openrouter", "ollama", "none"]
    model: str
    timeout_ms: PosInt = 1500
    daily_call_cap: PosInt = 200
    # USD per million tokens, for the cost tracker (section 11). 0 = unknown / free tier.
    price_in_usd_per_m: NonNegFloat = 0.0
    price_out_usd_per_m: NonNegFloat = 0.0
    base_url: str | None = Field(
        default=None, description="Only for ollama (e.g. http://127.0.0.1:11434)."
    )


class AIConfig(_Strict):
    enabled: bool = False
    # Model IDs chosen from each provider's docs on 2026-11-28 (DECISIONS.md D52).
    slot1: AISlot = AISlot(provider="gemini", model="gemini-3.5-flash-lite")
    slot2: AISlot = AISlot(
        provider="anthropic",
        model="claude-haiku-5-5",
        price_in_usd_per_m=0.10,
        price_out_usd_per_m=0.50,
    )


class CallConfig(_Strict):
    """Urgent alerts as Telegram voice calls (D172); on once ALGO_CALLMEBOT_USER is set."""

    enabled: bool = True
    start: dt.time = dt.time(8, 30)  # calls only in this window, on trading days
    stop: dt.time = dt.time(15, 45)
    min_gap_s: PosInt = 600  # at most one call per 10 minutes
    lang: str = "en-IN-Standard-A"
    repeat: PosInt = 2
    skip_categories: tuple[str, ...] = ("SERVER",)  # critical but not worth a call


class TelegramConfig(_Strict):
    enabled: bool = False
    owner_chat_id: int | None = None
    login_reminder: dt.time = dt.time(8, 45)
    holiday_notice: dt.time = dt.time(18, 0)  # the evening before a market holiday (D170)
    call: CallConfig = CallConfig()
    mute_paper_trade_alerts: bool = False
    engine_heartbeat_timeout_s: PosInt = 20


class RecorderConfig(_Strict):
    start: dt.time = dt.time(9, 0)
    stop: dt.time = dt.time(15, 35)
    raw_tick_retention_days: PosInt = 30
    underlyings: tuple[str, ...] = ("NIFTY", "BANKNIFTY")


class ArchiveConfig(_Strict):
    """Per-second market archive (D115): its own process and Flattrade connection, so it
    can be paused or stopped without touching trading."""

    enabled: bool = True
    start: dt.time = dt.time(9, 0)
    stop: dt.time = dt.time(15, 31)
    underlyings: tuple[str, ...] = ("NIFTY", "BANKNIFTY")  # index + near-month future
    option_underlyings: tuple[str, ...] = ("NIFTY",)
    option_expiries: PosInt = 2  # current + next weekly
    strikes_each_side: PosInt = 10  # ATM +/- n, CE and PE; follows the price
    max_contracts: PosInt = 220
    keep_raw_ticks: bool = True  # export the database's raw ticks before they are pruned
    dir: str = "data/archive"


class ServerPlan(_Strict):
    name: str
    ram_gb: float
    vcpu: int
    disk_gb: int
    transfer_tb: float
    usd_month: float


class ServerHealthConfig(_Strict):
    """Server limits (D115): Telegram at warn/critical; the archive pauses under pressure
    and its oldest days are deleted when the disk stays full. Trading is never touched."""

    warn_pct: Pct = 80
    critical_pct: Pct = 90
    sample_s: PosInt = 15
    cpu_sustain_min: PosInt = 5  # CPU must stay high this long before it counts
    steal_warn_pct: Pct = 20  # Lightsail CPU credits used up: the box is being slowed
    prune_after_days: PosInt = 3  # disk >= warn this many days in a row: delete oldest
    prune_to_pct: Pct = 75
    pause_mem_avail_pct: Pct = 10
    resume_after_min: PosInt = 10
    max_pauses_per_day: PosInt = 3
    monthly_transfer_gb: Annotated[float, Field(gt=0)] = 1024.0  # plan allowance (in+out)
    # Lightsail Linux plans with a public IPv4 (approximate; check the console before buying)
    plans: tuple[ServerPlan, ...] = (
        ServerPlan(name="1 GB", ram_gb=1, vcpu=2, disk_gb=40, transfer_tb=2, usd_month=7),
        ServerPlan(name="2 GB", ram_gb=2, vcpu=2, disk_gb=60, transfer_tb=3, usd_month=12),
        ServerPlan(name="4 GB", ram_gb=4, vcpu=2, disk_gb=80, transfer_tb=4, usd_month=24),
        ServerPlan(name="8 GB", ram_gb=8, vcpu=2, disk_gb=160, transfer_tb=5, usd_month=44),
        ServerPlan(name="16 GB", ram_gb=16, vcpu=4, disk_gb=320, transfer_tb=6, usd_month=84),
    )


class UnderlyingCostModel(_Strict):
    half_spread_points: NonNegFloat  # added to buys, taken from sells (modeled layer)
    iv_vs_vix: Annotated[float, Field(gt=0)]  # ATM IV = India VIX x this (documented guess)


class ResearchConfig(_Strict):
    """Backtest assumptions (section 16.4). Every one is printed in the report."""

    out_of_sample_from: dt.date | None = Field(
        default=None, description="Data on/after this date is out-of-sample (fix before use)."
    )
    frozen_registry: str = "reports/frozen_configs.json"
    risk_free_rate: NonNegFloat = 0.065
    slippage_ticks_per_side: Annotated[int, Field(ge=0)] = 1
    option_tick: NonNegFloat = 0.05
    costs: dict[str, UnderlyingCostModel] = Field(
        default_factory=lambda: {
            "NIFTY": UnderlyingCostModel(half_spread_points=0.5, iv_vs_vix=1.0),
            "BANKNIFTY": UnderlyingCostModel(half_spread_points=1.5, iv_vs_vix=1.15),
        }
    )
    iv_sensitivity: tuple[float, ...] = (0.8, 1.0, 1.2)
    # free 5-year option candles (D117): "auto" = used once `dhan_check` has found them
    # equal to Fyers' own (trust rule), "on" = always, "off" = never
    dhan_options: Literal["auto", "on", "off"] = "auto"
    forward_window_min: PosInt = 60  # for MFE/MAE "signal quality" window
    execution_broker: Literal["flattrade", "fyers"] = "flattrade"
    bootstrap_samples: PosInt = 2000
    grid_rvol: tuple[float, ...] = (1.5, 2.0, 2.5)
    grid_tol: tuple[float, ...] = (0.15, 0.25, 0.4)
    grid_min_range_atr: tuple[float, ...] = (0.6, 0.8, 1.0)
    grid_pdh_buffer: tuple[float, ...] = (0.1, 0.25, 0.5)


class DatabaseConfig(_Strict):
    url: str = "sqlite:///data/platform.db"
    sqlite_busy_timeout_ms: PosInt = 5000


class DashboardConfig(_Strict):
    bind_host: str = "127.0.0.1"
    port: PosInt = 8600
    lab_port: PosInt = 8601  # the always-on Backtest Lab service (same hosts, same password)
    extra_bind_hosts: tuple[str, ...] = Field(
        default=(), description="e.g. the Tailscale IP. Never 0.0.0.0 without HTTPS + login."
    )

    @model_validator(mode="after")
    def _no_public_bind(self) -> DashboardConfig:
        for h in (self.bind_host, *self.extra_bind_hosts):
            if h in ("0.0.0.0", "::"):  # noqa: S104 - this is the check that forbids it
                raise ValueError(
                    "binding to all interfaces is not allowed; bind 127.0.0.1 and the "
                    "Tailscale IP only (brief section 15)"
                )
        return self


class PlatformConfig(_Strict):
    schema_version: Literal[1] = 1
    instance: InstanceConfig = InstanceConfig()
    risk: RiskConfig = RiskConfig()
    # Limits for the REAL (real-money) book only (D149). None = the REAL book uses `risk`.
    risk_real: RiskConfig | None = None
    time_guards: TimeGuards = TimeGuards()
    freshness: FreshnessGuards = FreshnessGuards()
    rate_limits: RateLimits = RateLimits()
    execution: ExecutionMechanics = ExecutionMechanics()
    modes: ModesConfig = ModesConfig()
    contracts: ContractSelection = ContractSelection()
    gate: GateThresholds = GateThresholds()
    routing: RoutingConfig = RoutingConfig()
    ai: AIConfig = AIConfig()
    telegram: TelegramConfig = TelegramConfig()
    recorder: RecorderConfig = RecorderConfig()
    archive: ArchiveConfig = ArchiveConfig()
    server: ServerHealthConfig = ServerHealthConfig()
    database: DatabaseConfig = DatabaseConfig()
    dashboard: DashboardConfig = DashboardConfig()
    research: ResearchConfig = ResearchConfig()
    strategies: tuple[StrategyEntry, ...] = ()

    def risk_for(self, book: str) -> RiskConfig:
        """The REAL book has its own, smaller limits when `risk_real` is set (D149)."""
        if book == "REAL" and self.risk_real is not None:
            return self.risk_real
        return self.risk

    @model_validator(mode="after")
    def _semantic_checks(self) -> PlatformConfig:
        ids = [s.id for s in self.strategies]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate strategy id in config")
        for s in self.strategies:
            row = seed_row(s.id)
            if row is None:
                raise ValueError(f"strategy {s.id!r} has no strategies-table row")
            # A typo in a parameter name must fail loudly, never fall back to a default.
            model = STRATEGY_PARAMS.get(s.id)
            if model is None:
                if s.params:
                    raise ValueError(f"strategy {s.id}: placeholder takes no params")
            else:
                model.model_validate(s.params)
            # Invariant 14: options strategies never fall back to SEMI entries.
            if row.segment is Segment.OPTIONS and s.semi_fallback:
                raise ValueError(f"strategy {s.id}: semi_fallback is not allowed for options")
            # Invariant 10: every restart comes up in PAPER. The *requested* mode may be
            # stored; the effective mode is resolved at runtime. Here we only forbid SEMI
            # requests for strategies that disallow it.
            if s.requested_mode is Mode.SEMI and not s.allow_semi:
                raise ValueError(f"strategy {s.id}: SEMI requested but allow_semi=false")
        configured = {s.id for s in self.strategies}
        for sid in self.modes.live_strategies:
            if sid not in configured:
                raise ValueError(f"modes.live_strategies: {sid!r} is not a configured strategy")
        for sid, sides in self.modes.live_sides.items():
            if sid not in configured:
                raise ValueError(f"modes.live_sides: {sid!r} is not a configured strategy")
            if not sides:
                raise ValueError(f"modes.live_sides: {sid!r} lists no side")
        if self.risk.segment_allocation.enabled:
            alloc = self.risk.segment_allocation
            if alloc.options_inr + alloc.stock_inr > self.risk.capital_inr:
                raise ValueError("segment allocation exceeds capital")
        return self

    def strategy_params(self, strategy_id: str) -> BaseModel:
        """The validated params model (all defaults filled in) for one strategy."""
        entry = next(s for s in self.strategies if s.id == strategy_id)
        return STRATEGY_PARAMS[strategy_id].model_validate(entry.params)
