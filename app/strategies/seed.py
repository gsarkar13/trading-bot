"""Seed rows of the strategies table (brief section 6.3).

Kept free of other app imports so the config schema can use it (segment checks).
`target_code_status` is what this build will deliver; the live `code_status` is derived
from the plugin registry (`app.strategies.registry.code_status`).
"""

from __future__ import annotations

from dataclasses import dataclass

from app.core.types import CodeStatus, Segment, StrategyStage


@dataclass(frozen=True)
class SeedRow:
    priority: int
    id: str
    name: str
    segment: Segment
    underlyings: tuple[str, ...]
    stage: StrategyStage
    target_code_status: CodeStatus  # what this build will deliver (Phase 1 for 1 and 2)
    notes: str


_IDX = ("NIFTY", "BANKNIFTY")
_N200 = ("NIFTY200-universe",)

SEED_ROWS: tuple[SeedRow, ...] = (
    SeedRow(
        1,
        "ema200_hammer_rvol_oi",
        "EMA200 hammer + RVOL + OI pulse",
        Segment.OPTIONS,
        _IDX,
        StrategyStage.BACKTEST,
        CodeStatus.IMPLEMENTED,
        "Primary hypothesis under test",
    ),
    SeedRow(
        2,
        "pdh_pdl_breakout",
        "PDH/PDL breakout",
        Segment.OPTIONS,
        _IDX,
        StrategyStage.BACKTEST,
        CodeStatus.IMPLEMENTED,
        "Baseline benchmark every strategy must beat",
    ),
    SeedRow(
        3,
        "nr7_breakout",
        "NR7 breakout",
        Segment.OPTIONS,
        _IDX,
        StrategyStage.IDEA,
        CodeStatus.PLACEHOLDER,
        "Strongest edge idea from earlier research (volatility expansion after a "
        "narrow day); next to build",
    ),
    SeedRow(
        4,
        "orb",
        "Opening range breakout (ORB)",
        Segment.OPTIONS,
        _IDX,
        StrategyStage.IDEA,
        CodeStatus.PLACEHOLDER,
        "Most trades, so quickest to prove or reject statistically",
    ),
    SeedRow(
        5,
        "monthly_momentum",
        "Monthly momentum rotation",
        Segment.STOCK,
        _N200,
        StrategyStage.IDEA,
        CodeStatus.PLACEHOLDER,
        "Hold top 2-3 Nifty 200 stocks by 6/12-month return, rebalance monthly",
    ),
    SeedRow(
        6,
        "vwap_pullback",
        "VWAP pullback momentum",
        Segment.OPTIONS,
        _IDX,
        StrategyStage.IDEA,
        CodeStatus.PLACEHOLDER,
        "A Pine Script version exists",
    ),
    SeedRow(
        7,
        "orb_adx",
        "ORB + ADX filter",
        Segment.OPTIONS,
        _IDX,
        StrategyStage.IDEA,
        CodeStatus.PLACEHOLDER,
        "A Pine Script version exists",
    ),
    SeedRow(
        8,
        "swing_pullback",
        "Swing pullback in uptrend",
        Segment.STOCK,
        _N200,
        StrategyStage.IDEA,
        CodeStatus.PLACEHOLDER,
        "Buy short dips above the 200-day average, hold 3-10 days",
    ),
    SeedRow(
        9,
        "intraday_stock_breakout",
        "Intraday stock breakout",
        Segment.STOCK,
        _N200,
        StrategyStage.IDEA,
        CodeStatus.PLACEHOLDER,
        "Cheapest per trade, hardest edge",
    ),
    SeedRow(
        10,
        "initial_balance",
        "Initial Balance",
        Segment.OPTIONS,
        _IDX,
        StrategyStage.DROPPED,
        CodeStatus.PLACEHOLDER,
        "Dropped: redundant with ORB, worse entries for a buyer",
    ),
    SeedRow(
        11,
        "liquidity_sweep_mss",
        "Liquidity sweep + MSS",
        Segment.OPTIONS,
        _IDX,
        StrategyStage.EXCLUDED,
        CodeStatus.PLACEHOLDER,
        "Excluded: signal rules are subjective, can't be backtested fairly",
    ),
    SeedRow(
        12,
        "ema200_reversal",
        "EMA200 reversal candle, 15m/30m (+ volume)",
        Segment.OPTIONS,
        ("NIFTY",),
        StrategyStage.DROPPED,
        CodeStatus.PLACEHOLDER,
        "Dropped 2026-12-03 (D79): replaced by the 1-minute pullback-entry versions",
    ),
    SeedRow(
        13,
        "pivot_r1s1_15m",
        "Pivot R1/S1 breakout, 15m, 2R",
        Segment.OPTIONS,
        ("NIFTY",),
        StrategyStage.PAPER,
        CodeStatus.IMPLEMENTED,
        "Backtest Lab Candidate (2026-12-03): +1,122/+883 per trade older/unseen, 10/13 "
        "months positive",
    ),
    SeedRow(
        14,
        "pivot_cpr_15m",
        "Narrow CPR breakout, 15m, 2R",
        Segment.OPTIONS,
        ("NIFTY",),
        StrategyStage.PAPER,
        CodeStatus.IMPLEMENTED,
        "Backtest Lab Candidate (2026-12-03): +884/+858 per trade older/unseen, 9/13 months",
    ),
    SeedRow(
        15,
        "camarilla_breakout_5m",
        "Camarilla H4/L4 breakout, 5m, 1.5R",
        Segment.OPTIONS,
        ("NIFTY",),
        StrategyStage.PAPER,
        CodeStatus.IMPLEMENTED,
        "Backtest Lab Candidate (2026-12-03): +478/+879 per trade older/unseen, 9/13 months",
    ),
    SeedRow(
        16,
        "ema9_21_15m",
        "EMA 9/21 crossover, 15m, 2R",
        Segment.OPTIONS,
        ("NIFTY",),
        StrategyStage.PAPER,
        CodeStatus.IMPLEMENTED,
        "Backtest Lab Candidate (2026-12-03): +524/+605 per trade older/unseen, 8/13 months",
    ),
    SeedRow(
        17,
        "ema200_reversal_1m",
        "EMA200 reversal 15m/30m, 1-minute pullback entry",
        Segment.OPTIONS,
        ("NIFTY",),
        StrategyStage.PAPER,
        CodeStatus.IMPLEMENTED,
        "Trader's refinement (2026-12-03): same setup as ema200_reversal, entry on a "
        "1-minute candle after a pullback into the setup candle (smaller stop)",
    ),
    SeedRow(
        18,
        "ema200_reversal_1m_last1",
        "EMA200 reversal 1m pullback, volume > last candle",
        Segment.OPTIONS,
        ("NIFTY",),
        StrategyStage.PAPER,
        CodeStatus.IMPLEMENTED,
        "Trader's variant (2026-12-03): setup candle's volume above the previous candle's",
    ),
    SeedRow(
        19,
        "ema200_reversal_1m_avg3",
        "EMA200 reversal 1m pullback, volume > average of last 3",
        Segment.OPTIONS,
        ("NIFTY",),
        StrategyStage.PAPER,
        CodeStatus.IMPLEMENTED,
        "Trader's variant (2026-12-03): setup candle's volume above the average of the previous 3",
    ),
    SeedRow(
        20,
        "pdh_pdl_reversal_15m",
        "PDH/PDL reversal candle, 15m (+ volume)",
        Segment.OPTIONS,
        ("NIFTY",),
        StrategyStage.PAPER,
        CodeStatus.IMPLEMENTED,
        "Trader's rule (2026-12-03): 15m reversal pattern at yesterday's high/low (touch "
        "or poke through, close back inside), volume above the average of 3",
    ),
    SeedRow(
        21,
        "pdh_pdl_reversal_1m",
        "PDH/PDL reversal 15m, 1-minute pullback entry",
        Segment.OPTIONS,
        ("NIFTY",),
        StrategyStage.PAPER,
        CodeStatus.IMPLEMENTED,
        "Same setup as pdh_pdl_reversal_15m, entry on a 1-minute candle after a pullback "
        "into the setup candle (smaller stop)",
    ),
)

SEED_IDS = frozenset(r.id for r in SEED_ROWS)


def seed_row(strategy_id: str) -> SeedRow | None:
    return next((r for r in SEED_ROWS if r.id == strategy_id), None)
