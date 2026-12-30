"""The strategy lab's catalog: ~110 strategies from the families in `families.py` plus
the two production strategies, each with a stable id, a readable name and a one-line
description. Variants differ by timeframe, target (rr) or one setting; nothing here was
tuned on data (the settings are the textbook / most-quoted ones)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any

from app.research.lab import families as F
from app.research.lab.base import LabParams, LabStrategy
from app.strategies.base import StrategyPlugin


@dataclass(frozen=True)
class StrategyDef:
    id: str
    name: str
    family: str
    description: str
    make: Callable[[], StrategyPlugin]
    params: dict[str, Any] = field(default_factory=dict)
    production: bool = False  # one of the platform's live strategies
    bucket: str = "research"  # "paper": the paper strategies (D77-D81)


def _lab(cls: type[LabStrategy], sid: str, name: str, desc: str, **params: Any) -> StrategyDef:
    p = LabParams(**params)
    return StrategyDef(sid, name, cls.family, desc, lambda: cls(sid, p), dict(p.model_dump()))


def _tfn(tf: int) -> str:
    return f"{tf}m"


def build_catalog() -> list[StrategyDef]:
    out: list[StrategyDef] = []
    add = out.append
    # opening range breakouts
    for m in (5, 15, 30):
        for rr in (1.5, 2.0):
            for half in (False, True):
                add(
                    _lab(
                        F.OpeningRange,
                        f"orb{m}_r{rr:g}{'_half' if half else ''}",
                        f"ORB {m}-min, {rr:g}R, stop {'mid-range' if half else 'other side'}",
                        f"Break of the first {m} minutes' high/low on 5m closes (until 13:00).",
                        tf=5,
                        rr=rr,
                        or_min=m,
                        half_stop=half,
                    )
                )
    for m in (15, 30):
        add(
            _lab(
                F.OpeningRange,
                f"orb{m}_vwap",
                f"ORB {m}-min + VWAP filter, 2R",
                "ORB only when price is on the breakout side of VWAP.",
                tf=5,
                rr=2.0,
                or_min=m,
                vwap=True,
            )
        )
        add(
            _lab(
                F.OpeningRange,
                f"orb{m}_adx",
                f"ORB {m}-min + ADX>20, 2R",
                "ORB only when the 5m ADX(14) shows a trend (>20).",
                tf=5,
                rr=2.0,
                or_min=m,
                adx_min=20,
            )
        )
    for rr in (1.5, 2.0):
        add(
            _lab(
                F.OpeningRange,
                f"ib60_r{rr:g}",
                f"Initial balance (60-min) breakout, {rr:g}R",
                "Break of the first hour's high/low.",
                tf=5,
                rr=rr,
                or_min=60,
            )
        )
    for first in (5, 15):
        for rr in (1.5, 2.0):
            add(
                _lab(
                    F.FirstCandleBreak,
                    f"first{first}_r{rr:g}",
                    f"First {first}-min candle breakout, {rr:g}R",
                    f"Break of the day's first {first}-minute candle (until 12:00).",
                    tf=5,
                    rr=rr,
                    first=first,
                )
            )
    # previous-day levels
    for tf in (1, 5, 15):
        add(
            _lab(
                F.PrevDayBreak,
                f"pdhl_break_{tf}m",
                f"PDH/PDL breakout, {_tfn(tf)}, 2R",
                "Close beyond yesterday's high/low + 0.25 ATR; stop 1.5 ATR.",
                tf=tf,
                rr=2.0,
            )
        )
    add(
        _lab(
            F.PrevDayBreak,
            "pdhl_break_5m_nobuf",
            "PDH/PDL breakout, 5m, no buffer, 2R",
            "Close beyond yesterday's high/low; stop 1.5 ATR.",
            tf=5,
            rr=2.0,
            buf=0.0,
        )
    )
    for tf in (5, 15):
        for rr in (1.5, 2.0):
            add(
                _lab(
                    F.PrevDaySweep,
                    f"sweep_{tf}m_r{rr:g}",
                    f"PDH/PDL liquidity sweep reversal, {_tfn(tf)}, {rr:g}R",
                    "Price pokes beyond yesterday's high/low then closes back inside: fade it.",
                    tf=tf,
                    rr=rr,
                )
            )
    for n in (4, 7):
        for rr in (1.5, 2.0):
            add(
                _lab(
                    F.NRBreakout,
                    f"nr{n}_r{rr:g}",
                    f"NR{n} day breakout, {rr:g}R",
                    f"Yesterday had the narrowest range of {n} days: trade its breakout.",
                    tf=5,
                    rr=rr,
                    n=n,
                )
            )
    for tf in (5, 15):
        for rr in (1.5, 2.0):
            add(
                _lab(
                    F.InsideBar,
                    f"inside_{tf}m_r{rr:g}",
                    f"Inside bar breakout, {_tfn(tf)}, {rr:g}R",
                    "Break of the mother candle, with the 20-EMA.",
                    tf=tf,
                    rr=rr,
                )
            )
    for tf, n in ((5, 20), (15, 20), (5, 55)):
        add(
            _lab(
                F.Donch,
                f"donchian{n}_{tf}m",
                f"Donchian {n} breakout, {_tfn(tf)}, 2R",
                f"Close beyond the last {n} candles' high/low.",
                tf=tf,
                rr=2.0,
                n=n,
            )
        )
    for mode, label in (
        ("cpr", "Narrow CPR breakout"),
        ("r1s1", "Pivot R1/S1 breakout"),
        ("bounce", "Pivot S1/R1 bounce"),
    ):
        for tf in (5, 15):
            add(
                _lab(
                    F.Pivots,
                    f"pivot_{mode}_{tf}m",
                    f"{label}, {_tfn(tf)}, 2R",
                    "Classic floor pivots from yesterday's high/low/close.",
                    tf=tf,
                    rr=2.0,
                    mode=mode,
                )
            )
    for mode, label in (
        ("reversal", "Camarilla H3/L3 reversal"),
        ("breakout", "Camarilla H4/L4 breakout"),
    ):
        for tf in (5, 15):
            add(
                _lab(
                    F.Camarilla,
                    f"camarilla_{mode}_{tf}m",
                    f"{label}, {_tfn(tf)}, 1.5R",
                    "Camarilla levels from yesterday.",
                    tf=tf,
                    rr=1.5,
                    mode=mode,
                )
            )
    # gaps and the open
    for mode, label in (("go", "Gap and go"), ("fill", "Gap fill fade")):
        for g in (0.3, 0.5):
            add(
                _lab(
                    F.Gap,
                    f"gap_{mode}_{g:g}",
                    f"{label} (gap > {g:g}%), 2R",
                    "Uses the first 15-minute candle after a gap.",
                    tf=5,
                    rr=2.0,
                    mode=mode,
                    min_gap=g,
                )
            )
    for pct in (0.4, 0.6):
        add(
            _lab(
                F.OpeningDrive,
                f"opening_drive_{pct:g}",
                f"Opening drive pullback (>{pct:g}% in 30 min), 2R",
                "Strong first 30 minutes: buy the first pullback that resumes.",
                tf=5,
                rr=2.0,
                pct=pct,
            )
        )
    # trend following
    for f_, s_ in ((9, 21), (5, 20), (20, 50)):
        for tf in (5, 15):
            add(
                _lab(
                    F.MACross,
                    f"ema{f_}_{s_}_{tf}m",
                    f"EMA {f_}/{s_} crossover, {_tfn(tf)}, 2R",
                    "Fast EMA crosses the slow EMA; stop 1.5 ATR.",
                    tf=tf,
                    rr=2.0,
                    fast=f_,
                    slow=s_,
                )
            )
    for tf in (5, 15):
        add(
            _lab(
                F.MACross,
                f"ema9_21_vwap_{tf}m",
                f"EMA 9/21 crossover + VWAP, {_tfn(tf)}, 2R",
                "Crossover only on the matching side of VWAP.",
                tf=tf,
                rr=2.0,
                fast=9,
                slow=21,
                vwap=True,
            )
        )
    for n, mult in ((10, 3.0), (7, 3.0), (10, 2.0)):
        for tf in (5, 15):
            add(
                _lab(
                    F.SupertrendFlip,
                    f"supertrend_{n}_{mult:g}_{tf}m",
                    f"Supertrend ({n},{mult:g}) flip, {_tfn(tf)}, 2R",
                    "Trade the Supertrend direction change; stop at the line.",
                    tf=tf,
                    rr=2.0,
                    n=n,
                    mult=mult,
                )
            )
    for tf in (5, 15):
        add(
            _lab(
                F.SupertrendFlip,
                f"supertrend_ema200_{tf}m",
                f"Supertrend (10,3) + EMA200, {_tfn(tf)}, 2R",
                "Supertrend flips only with the 200-EMA trend.",
                tf=tf,
                rr=2.0,
                n=10,
                mult=3.0,
                ema200=True,
            )
        )
    for tf in (5, 15):
        for zero in (False, True):
            add(
                _lab(
                    F.MACDCross,
                    f"macd_{tf}m{'_zero' if zero else ''}",
                    f"MACD cross{' (trend side of zero)' if zero else ''}, {_tfn(tf)}, 2R",
                    "MACD(12,26,9) crosses its signal line.",
                    tf=tf,
                    rr=2.0,
                    zero=zero,
                )
            )
    for cls, key, label, desc in (
        (
            F.ADXPullback,
            "adx_pullback",
            "ADX>25 pullback to EMA20",
            "Strong trend; buy the dip to the 20-EMA.",
        ),
        (F.PSARFlip, "psar", "Parabolic SAR flip + EMA50", "SAR flips in the 50-EMA's direction."),
        (
            F.HeikinAshiFlip,
            "heikin_ashi",
            "Heikin-Ashi colour change + EMA20",
            "After 3+ candles of one colour.",
        ),
        (
            F.ThreeCandle,
            "three_candle",
            "Three-candle momentum",
            "Three strong candles in one direction.",
        ),
        (
            F.StochStrat,
            "stochastic",
            "Stochastic cross from extremes + EMA50",
            "%K/%D cross out of <20 / >80.",
        ),
        (F.Keltner, "keltner", "Keltner channel breakout", "Close outside EMA20 +- 2 ATR."),
        (
            F.SMAPullback,
            "sma_pullback",
            "SMA20 pullback in SMA50 trend",
            "Close back over the 20-SMA in a trend.",
        ),
    ):
        for tf in (5, 15):
            add(_lab(cls, f"{key}_{tf}m", f"{label}, {_tfn(tf)}, 2R", desc, tf=tf, rr=2.0))
    # VWAP and oscillators
    for mode, label in (("cross", "VWAP cross + EMA20"), ("pullback", "VWAP pullback in trend")):
        for tf in (5, 15):
            add(
                _lab(
                    F.VWAPStrat,
                    f"vwap_{mode}_{tf}m",
                    f"{label}, {_tfn(tf)}, 2R",
                    "VWAP from the futures volume, reset daily.",
                    tf=tf,
                    rr=2.0,
                    mode=mode,
                )
            )
    for mode, label in (
        ("reversal", "RSI 30/70 reversal"),
        ("momentum", "RSI 50 momentum + EMA50"),
        ("rsi2", "RSI(2) dip in EMA200 trend"),
    ):
        for tf in (5, 15):
            add(
                _lab(
                    F.RSIStrat,
                    f"rsi_{mode}_{tf}m",
                    f"{label}, {_tfn(tf)}, {1.5 if mode != 'momentum' else 2:g}R",
                    "RSI on the strategy's timeframe.",
                    tf=tf,
                    rr=1.5 if mode != "momentum" else 2.0,
                    mode=mode,
                )
            )
    for mode, label in (
        ("squeeze", "Bollinger squeeze breakout"),
        ("revert", "Bollinger band re-entry"),
    ):
        for tf in (5, 15):
            add(
                _lab(
                    F.BollStrat,
                    f"bb_{mode}_{tf}m",
                    f"{label}, {_tfn(tf)}, {2 if mode == 'squeeze' else 1.5:g}R",
                    "Bollinger(20, 2).",
                    tf=tf,
                    rr=2.0 if mode == "squeeze" else 1.5,
                    mode=mode,
                )
            )
    # candle patterns
    for at, tfs in (("ema", (5, 15)), ("vwap", (5,))):
        for tf in tfs:
            add(
                _lab(
                    F.Engulfing,
                    f"engulfing_{at}_{tf}m",
                    f"Engulfing at {at.upper()}, {_tfn(tf)}, 2R",
                    "Engulfing candle touching the level, with the 50-EMA.",
                    tf=tf,
                    rr=2.0,
                    at=at,
                )
            )
    for at, tfs in (("vwap", (5, 15)), ("ema", (5,))):
        for tf in tfs:
            add(
                _lab(
                    F.PinBar,
                    f"pinbar_{at}_{tf}m",
                    f"Hammer/shooting star at {at.upper()}, {_tfn(tf)}, 2R",
                    "Pin bar rejecting the level, with the 50-EMA.",
                    tf=tf,
                    rr=2.0,
                    at=at,
                )
            )
    # the trader's EMA200 reversal rule, each timeframe on its own, entered at the setup
    # candle's close and with the 1-minute pullback entry (the paper strategies
    # `ema200_reversal_1m*` run 15m and 30m together)
    for tf in (15, 30):
        add(
            _lab(
                F.Ema200Reversal,
                f"ema200_rev_{tf}m",
                f"EMA200 reversal candle, {_tfn(tf)} only, 2R",
                "Touch of this timeframe's 200 EMA + hammer/star, engulfing, morning/evening "
                "star, piercing/dark cloud, on volume above each of the last 3 candles.",
                tf=tf,
                rr=2.0,
                ema_period=200,
                touch_tol_atr=0.25,
                vol_lookback=3,
                vol_rule="above_each",
                min_range_atr=0.5,
            )
        )
        add(
            _lab(
                F.Ema200ReversalPullback,
                f"ema200_pb_{tf}m",
                f"EMA200 reversal, {_tfn(tf)} only, 1-minute pullback entry",
                "Same setup; enter on a 1-minute candle after a 30% pullback into the "
                "setup candle; stop beyond the pattern; target = the original 2R target.",
                tf=tf,
                rr=2.0,
                ema_period=200,
                touch_tol_atr=0.25,
                vol_lookback=3,
                vol_rule="above_each",
                min_range_atr=0.5,
                pullback_pct=0.3,
            )
        )
    # dropped from paper on 2026-12-04 (D79-D81); still tested here under the same ids
    for sid, label, lookback in (
        ("ema200_reversal_1m", "volume > each of last 3", 3),
        ("ema200_reversal_1m_last1", "volume > last candle", 1),
    ):
        add(_ema200_both(sid, f"EMA200 reversal 15m + 30m, 1-minute pullback, {label}", lookback))
    pdh = {"touch_tol_atr": 0.25, "vol_lookback": 3, "vol_rule": "above_average"}
    add(
        _lab(
            F.PrevDayReversal,
            "pdh_pdl_reversal_15m",
            "PDH/PDL reversal candle, 15m, 2R",
            "15m reversal pattern at yesterday's high/low, volume above the average of 3.",
            tf=15,
            rr=2.0,
            min_range_atr=0.5,
            **pdh,
        )
    )
    add(
        _lab(
            F.PrevDayReversalPullback,
            "pdh_pdl_reversal_1m",
            "PDH/PDL reversal 15m, 1-minute pullback entry",
            "Same setup; entry on a 1-minute candle after a 30% pullback into it.",
            tf=15,
            rr=2.0,
            min_range_atr=0.5,
            pullback_pct=0.3,
            **pdh,
        )
    )
    out += price_action_defs()
    return out


def price_action_defs() -> list[StrategyDef]:
    """Candle formations and patterns confirmed by volume, and volume-profile levels
    (D108), each on 5- and 15-minute candles."""
    from app.research.lab import price_action as pa

    rows: list[tuple[type[LabStrategy], str, str, str, dict[str, Any]]] = [
        (
            pa.VolumeEngulfing,
            "vol_engulf",
            "Engulfing at level + volume >= 1.5x",
            "Engulfing at PDH/PDL, VWAP or the 15-min range, on 1.5x normal volume.",
            {"min_rvol": 1.5},
        ),
        (
            pa.VolumeClimax,
            "vol_climax",
            "Volume climax reversal",
            "Wide candle on 2.5x volume closing at its extreme, then a close back past its middle.",
            {"min_rvol": 2.5},
        ),
        (
            pa.VolumeDryUpPullback,
            "vol_dryup",
            "Low-volume pullback in trend",
            "Trend pullback to the 20-EMA on falling volume, resumed on normal volume.",
            {},
        ),
        (
            pa.StarReversal,
            "star_level",
            "Morning/evening star at level + volume",
            "Three-candle star at PDH/PDL, VWAP or the 15-min range, third candle on 1.2x volume.",
            {},
        ),
        (
            pa.ValueAreaReentry,
            "va_80",
            "Value-area 80% rule",
            "Opens outside yesterday's value area, two closes back inside: target the far edge.",
            {},
        ),
        (
            pa.ValueAreaRejection,
            "va_reject",
            "Value-area edge rejection -> POC",
            "Long wick through yesterday's VAH/VAL on 1.2x volume, back inside: target the POC.",
            {},
        ),
        (
            pa.VolumeBreakout,
            "vol_breakout",
            "Breakout candle with volume >= 2x",
            "Wide-bodied close beyond PDH/PDL or the 15-min range on 2x normal volume.",
            {"min_rvol": 2.0},
        ),
    ]
    out = []
    for cls, key, label, desc, extra in rows:
        for tf in (5, 15):
            out.append(
                _lab(cls, f"{key}_{tf}m", f"{label}, {_tfn(tf)}, 2R", desc, tf=tf, rr=2.0, **extra)
            )
    return out


def _ema200_both(sid: str, name: str, lookback: int) -> StrategyDef:
    """The EMA200 1-minute pullback rule on 15m and 30m together (as the engine plugin
    runs it), with the "above each of the last N candles" volume rule."""
    from app.config.schema import Ema200PullbackParams
    from app.strategies.lab_live import Ema200ReversalPullback

    params = Ema200PullbackParams(vol_lookback=lookback, vol_rule="above_each")
    cls = type(f"Lab_{sid}", (Ema200ReversalPullback,), {"id": sid})
    return StrategyDef(
        sid,
        name,
        F.Ema200ReversalPullback.family,
        "Same as the paper version with this volume rule (both timeframes).",
        _maker(cls, params, "lab"),
        params.model_dump(),
    )


def production_defs(cfg: Any) -> list[StrategyDef]:
    """The platform's two live strategies, with their current settings."""
    from app.config.loader import trade_config_hash
    from app.config.schema import Ema200HammerParams, PdhPdlParams
    from app.strategies.ema200_hammer import Ema200HammerRvolOi
    from app.strategies.pdh_pdl import PdhPdlBreakout

    s1, s2 = cfg.strategy_params("ema200_hammer_rvol_oi"), cfg.strategy_params("pdh_pdl_breakout")
    assert isinstance(s1, Ema200HammerParams) and isinstance(s2, PdhPdlParams)
    h1, h2 = (
        trade_config_hash(cfg, "ema200_hammer_rvol_oi"),
        trade_config_hash(cfg, "pdh_pdl_breakout"),
    )
    return [
        StrategyDef(
            "ema200_hammer_rvol_oi",
            "EMA200 hammer + RVOL (live strategy 1)",
            "Production",
            "The live strategy: 15m trend, 1m EMA200 touch, hammer, RVOL>2 (OI filter off here).",
            lambda: Ema200HammerRvolOi(s1, h1),
            s1.model_dump(),
            True,
        ),
        StrategyDef(
            "pdh_pdl_breakout",
            "PDH/PDL breakout (live strategy 2, baseline)",
            "Production",
            "The live baseline strategy with its current settings.",
            lambda: PdhPdlBreakout(s2, h2),
            s2.model_dump(),
            True,
        ),
    ]


def _maker(cls: type[StrategyPlugin], params: Any, h: str) -> Callable[[], StrategyPlugin]:
    return lambda: cls(params, h)


PAPER_PICKS = {
    "vol_engulf_15m": (
        "Engulfing at level + volume >= 1.5x, 15m, 2R (paper)",
        "Engulfing at PDH/PDL, VWAP or the 15-min range, on 1.5x normal volume.",
    ),
    "pivot_r1s1_15m": ("Pivot R1/S1 breakout, 15m, 2R (paper)", "Close beyond R1 / S1."),
    "pivot_cpr_15m": ("Narrow CPR breakout, 15m, 2R (paper)", "Narrow-CPR day: close beyond it."),
    "camarilla_breakout_5m": (
        "Camarilla H4/L4 breakout, 5m, 1.5R (paper)",
        "Candle opens inside and closes beyond H4 / L4.",
    ),
    "ema9_21_15m": ("EMA 9/21 crossover, 15m, 2R (paper)", "Fast EMA crosses the slow EMA."),
    "ema200_reversal_1m_avg3": (
        "EMA200 reversal 15m + 30m, 1-minute pullback, volume > average of 3 (paper)",
        "15m/30m candle touches its 200 EMA with a reversal pattern on volume above the "
        "average of the last 3; entry on a 1-minute candle after a pullback into it.",
    ),
    "supertrend_7_3_15m": (
        "Supertrend (7,3) flip, 15m, 2R (paper)",
        "Trade the Supertrend direction change; stop at the line.",
    ),
    "nr7_r1.5": (
        "NR7 day breakout, 1.5R (paper)",
        "Yesterday had the narrowest range of 7 days: trade its breakout.",
    ),
    "orb30_adx": (
        "ORB 30-min + ADX>20, 2R (paper)",
        "Break of the first 30 minutes' range, only when the 5m ADX(14) is above 20.",
    ),
    "pinbar_vwap_15m": (
        "Hammer/shooting star at VWAP, 15m, 2R (paper)",
        "Pin bar rejecting VWAP, in the 50-EMA's direction.",
    ),
}


def paper_defs(cfg: Any) -> list[StrategyDef]:
    """The paper strategies (D77-D81), run through the engine's own plugin classes with
    the configured settings, so the lab tests exactly what paper trading runs."""
    from app.config.loader import trade_config_hash
    from app.config.schema import STRATEGY_PARAMS
    from app.strategies.lab_live import LabLive
    from app.strategies.registry import get_plugin

    out = []
    configured = {s.id for s in cfg.strategies}
    for sid, (name, desc) in PAPER_PICKS.items():
        cls = get_plugin(sid)
        assert cls is not None and issubclass(cls, LabLive)
        params = cfg.strategy_params(sid) if sid in configured else STRATEGY_PARAMS[sid]()
        h = trade_config_hash(cfg, sid) if sid in configured else "default"
        out.append(
            StrategyDef(
                sid,
                name,
                cls.family_cls.family,
                desc,
                _maker(cls, params, h),
                params.model_dump(),
                True,
                "paper",
            )
        )
    return out


SIDEWAYS_ADX = 20.0  # 15-minute ADX(14) below this = ranging (D91)


def sideways_defs(paper: list[StrategyDef]) -> list[StrategyDef]:
    """Each paper strategy again, trading only while the 15-minute ADX(14) >= 20, so one
    lab run shows whether skipping sideways markets helps (bucket "sideways")."""
    from app.research.lab.regime import filtered

    return [
        StrategyDef(
            f"{d.id}_trend",
            d.name.replace(" (paper)", "") + " + sideways filter (15m ADX>=20)",
            d.family,
            d.description + " Only while the 15-minute ADX(14) is 20 or more.",
            filtered(d.make, SIDEWAYS_ADX),
            {**d.params, "sideways_adx_min": SIDEWAYS_ADX},
            False,
            "sideways",
        )
        for d in paper
    ]


CHAIN_IDS = (
    "chain_score_ce",  # D144: the combined chain score
    "chain_score_2lot_book",
    "chain_score_2lot_trail",
    "chain_skew_res_ce",  # D130/D131: single chain signals
    "chain_skew_cwrite_ce",
    "chain_skew_cwrite_ce_or",  # D158: the same entry with the opening-range gate
    "chain_cwrite_2lot_book",
    "chain_cwrite_2lot_trail",
)


def chain_defs(cfg: Any) -> list[StrategyDef]:
    """The option-chain paper strategies (D130-D144), run through the engine's own plugin
    classes with the configured settings. They need the chain: over 5 years the Lab reads
    it from the option history (D145); without it they make no trades."""
    from app.config.loader import trade_config_hash
    from app.config.schema import STRATEGY_PARAMS
    from app.strategies.registry import get_plugin
    from app.strategies.seed import seed_row

    out = []
    configured = {s.id for s in cfg.strategies}
    for sid in CHAIN_IDS:
        cls = get_plugin(sid)
        if cls is None:
            continue
        params = cfg.strategy_params(sid) if sid in configured else STRATEGY_PARAMS[sid]()
        h = trade_config_hash(cfg, sid) if sid in configured else "default"
        row = seed_row(sid)
        name = f"{row.name} (paper)" if row is not None else sid
        out.append(
            StrategyDef(
                sid,
                name,
                "Option chain",
                (cls.__doc__ or "").strip().splitlines()[0] if cls.__doc__ else sid,
                _maker(cls, params, h),
                params.model_dump(mode="json"),
                True,
                "chain",
            )
        )
    return out


CUSTOM_BEST_RR = {
    "str_p02": 4,
    "str_p02_pe": 4,
    "str_p01": 5,
    "str_p03": 2,
    "str_p04": 4,
    "str_p09": 5,
}


def custom_defs() -> list[StrategyDef]:
    """The trader's own multi-timeframe strategies (D150), each at targets of 2-5R; the
    name marks the trader's stated best target. Bucket "custom" (`--ids custom`)."""
    from app.research.lab import custom as C

    rows: list[tuple[type[LabStrategy], str, str, str, dict[str, Any]]] = [
        (
            C.StrP02,
            "str_p02",
            "STR_P02 4H Supertrend + 30m MACD zero-line + VWAP",
            "4H Supertrend(10,3) bias; 30m MACD crosses its signal beyond zero; 30m close "
            "beyond VWAP; both sides; stop 1 x 30m ATR.",
            {"tf": 30, "atr_mult": 1.0},
        ),
        (
            C.StrP02,
            "str_p02_pe",
            "STR_P02 puts only",
            "STR_P02 without the call side (D151: its calls lost money 2021-26).",
            {"tf": 30, "atr_mult": 1.0, "sides": "puts"},
        ),
        (
            C.StrBBBreak,
            "str_p01",
            "STR_P01 30m BB breakout + ADX + 15m EMA/volume/VWAP",
            "30m close > BB(20,2) upper, 30m ADX >= 18, 15m EMA9 > EMA21, 15m volume >= "
            "1.15 x avg(20), 15m close > VWAP; long only; stop 1.5 x 5m ATR.",
            {"tf": 5, "atr_mult": 1.5, "vwap": True},
        ),
        (
            C.StrP03,
            "str_p03",
            "STR_P03 Daily EMA21 bull + 30m Supertrend flip",
            "Prior daily close > daily EMA(21); 30m Supertrend(10,3) flips up; 30m close > "
            "VWAP; long only; stop 1 x 30m ATR.",
            {"tf": 30, "atr_mult": 1.0},
        ),
        (
            C.StrP04,
            "str_p04",
            "STR_P04 Daily EMA9/21 + 1H Supertrend flip + VWAP",
            "Prior day's EMA9 vs EMA21 bias; 1H Supertrend(10,3) flips that way; 1H close "
            "beyond VWAP; both sides; stop 1 x 30m ATR.",
            {"tf": 30, "atr_mult": 1.0},
        ),
        (
            C.StrBBBreak,
            "str_p09",
            "STR_P09 30m BB breakout + ADX + 15m EMA/volume, 15m ATR stop",
            "STR_P01 without the VWAP filter, stop 1.2 x 15m ATR; long only.",
            {"tf": 15, "atr_mult": 1.2, "vwap": False},
        ),
    ]
    out = []
    for cls, base, name, desc, params in rows:
        for rr in (2, 3, 4, 5):
            best = " (trader's best)" if CUSTOM_BEST_RR[base] == rr else ""
            d = _lab(cls, f"{base}_r{rr}", f"{name}, 1:{rr}{best}", desc, rr=float(rr), **params)
            out.append(replace(d, bucket="custom"))
    return out


def full_catalog(cfg: Any) -> list[StrategyDef]:
    import app.strategies.plugins  # noqa: F401  (registers the plugins)

    paper = paper_defs(cfg)
    ids = {d.id for d in paper}
    return [
        *production_defs(cfg),
        *paper,
        *chain_defs(cfg),
        *custom_defs(),
        *noise_area_defs(),
        *sideways_defs(paper),
        *(d for d in build_catalog() if d.id not in ids),
    ]


def noise_area_defs() -> list[StrategyDef]:
    """Noise-Area Momentum (D182): 3m 30-min checkpoint bands + hard/time stops."""
    from app.research.lab import custom as C

    return [
        _lab(
            C.NoiseAreaB,
            "noise_area_b_vwap",
            "Noise-Area Momentum (3m, hard SL + 2-cp time-stop, VWAP)",
            "30-min checkpoint close beyond 14-day noise band U(t)/L(t) and VWAP; stop "
            "clip(1.5*ATR3, 20, 40); exit on band/VWAP cross or 2 checkpoints < 0.75R.",
            tf=3,
            rr=2.0,
            use_vwap=True,
        ),
        _lab(
            C.NoiseAreaB,
            "noise_area_b_pure",
            "Noise-Area Momentum (3m, hard SL + 2-cp time-stop, bands only)",
            "30-min checkpoint close beyond 14-day noise band U(t)/L(t); stop "
            "clip(1.5*ATR3, 20, 40); exit on band cross or 2 checkpoints < 0.75R.",
            tf=3,
            rr=2.0,
            use_vwap=False,
        ),
    ]
