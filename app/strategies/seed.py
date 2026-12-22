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

    @property
    def default_active(self) -> bool:
        """The paper strategies start switched ON in PAPER (D110); everything else,
        and the test pilot, start off."""
        return (
            self.stage is StrategyStage.PAPER
            and self.target_code_status is CodeStatus.IMPLEMENTED
            and self.id != "test_pilot"
        )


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
        StrategyStage.DROPPED,
        CodeStatus.PLACEHOLDER,
        "Dropped 2026-12-04 (D81): the average-of-3 volume version is kept",
    ),
    SeedRow(
        18,
        "ema200_reversal_1m_last1",
        "EMA200 reversal 1m pullback, volume > last candle",
        Segment.OPTIONS,
        ("NIFTY",),
        StrategyStage.DROPPED,
        CodeStatus.PLACEHOLDER,
        "Dropped 2026-12-04 (D81): 21 of 24 entries same as the average-of-3 version",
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
        StrategyStage.DROPPED,
        CodeStatus.PLACEHOLDER,
        "Dropped 2026-12-04 (D81): lost money on the unseen period",
    ),
    SeedRow(
        21,
        "pdh_pdl_reversal_1m",
        "PDH/PDL reversal 15m, 1-minute pullback entry",
        Segment.OPTIONS,
        ("NIFTY",),
        StrategyStage.DROPPED,
        CodeStatus.PLACEHOLDER,
        "Dropped 2026-12-04 (D81): lost money on the unseen period",
    ),
    SeedRow(
        22,
        "supertrend_7_3_15m",
        "Supertrend (7,3) flip, 15m, 2R",
        Segment.OPTIONS,
        ("NIFTY",),
        StrategyStage.PAPER,
        CodeStatus.IMPLEMENTED,
        "Backtest Lab (D81): 18 trades, 67% win, PF 4.1, profitable in both periods",
    ),
    SeedRow(
        23,
        "nr7_r1.5",
        "NR7 day breakout, 5m, 1.5R",
        Segment.OPTIONS,
        ("NIFTY",),
        StrategyStage.PAPER,
        CodeStatus.IMPLEMENTED,
        "Backtest Lab (D81): 39 trades, 56% win, PF 2.2, profitable in both periods",
    ),
    SeedRow(
        24,
        "orb30_adx",
        "ORB 30-min + ADX>20, 5m, 2R",
        Segment.OPTIONS,
        ("NIFTY",),
        StrategyStage.PAPER,
        CodeStatus.IMPLEMENTED,
        "Backtest Lab (D81): 19 trades, 58% win, PF 2.7, profitable in both periods",
    ),
    SeedRow(
        25,
        "pinbar_vwap_15m",
        "Hammer/shooting star at VWAP, 15m, 2R",
        Segment.OPTIONS,
        ("NIFTY",),
        StrategyStage.PAPER,
        CodeStatus.IMPLEMENTED,
        "Trader's pick (D81): 67 trades, 45% win, PF 1.5, profitable in both periods",
    ),
    SeedRow(
        26,
        "test_pilot",
        "TEST PILOT (paper only, not a strategy)",
        Segment.OPTIONS,
        ("NIFTY",),
        StrategyStage.PAPER,
        CodeStatus.IMPLEMENTED,
        "D89: signals every 30 min to exercise the live paths; TEST book only: no "
        "money, no gate, no limits, not in P&L",
    ),
    SeedRow(
        27,
        "vol_engulf_15m",
        "Engulfing at level + volume >= 1.5x, 15m, 2R",
        Segment.OPTIONS,
        ("NIFTY",),
        StrategyStage.PAPER,
        CodeStatus.IMPLEMENTED,
        "Backtest Lab (D109): unseen 27 trades, 63% win, +1,444/trade, PF 3.5; Unstable "
        "(weaker older months): forward test on paper",
    ),
    SeedRow(
        28,
        "vol_engulf_5m",
        "Engulfing at level + volume >= 1.5x, 5m, 2R",
        Segment.OPTIONS,
        ("NIFTY",),
        StrategyStage.DROPPED,
        CodeStatus.IMPLEMENTED,
        "Dropped 2026-12-20 (D157): removed from paper by the trader; weekday study on "
        "complete days -116 (calls) / -366 (puts) per trade",
    ),
    SeedRow(
        29,
        "chain_skew_res_ce",
        "Option chain: calls on high put skew, call wall far, 3R",
        Segment.OPTIONS,
        ("NIFTY",),
        StrategyStage.PAPER,
        CodeStatus.IMPLEMENTED,
        "Chain study D129/D130 (beat 20/20 luck runs): 349 trades 2021-26, Rs 419/trade, "
        "35% win, PF 1.39, test Rs 601/trade; Day2-Day4",
    ),
    SeedRow(
        30,
        "chain_skew_cwrite_ce",
        "Option chain: calls on high put skew, little call writing, swing trail",
        Segment.OPTIONS,
        ("NIFTY",),
        StrategyStage.PAPER,
        CodeStatus.IMPLEMENTED,
        "Chain study D129/D130 (beat 20/20 luck runs): 445 trades 2021-26, Rs 328/trade, "
        "50% win, PF 1.49, test Rs 507/trade; Day1-Day4",
    ),
    SeedRow(
        31,
        "chain_cwrite_2lot_book",
        "Option chain 2-lot, lot 1: calls on high put skew, little call writing, book 2R",
        Segment.OPTIONS,
        ("NIFTY",),
        StrategyStage.PAPER,
        CodeStatus.IMPLEMENTED,
        "D131: with chain_cwrite_2lot_trail = the study's 2-lot setup (vwap+half2R): 444 "
        "trades, Rs 275/lot/trade, 40% win, PF 1.35, test Rs 601; switch both on for 2 lots",
    ),
    SeedRow(
        32,
        "chain_cwrite_2lot_trail",
        "Option chain 2-lot, lot 2: same entry, stop to entry at 2R, rides",
        Segment.OPTIONS,
        ("NIFTY",),
        StrategyStage.PAPER,
        CodeStatus.IMPLEMENTED,
        "D131: lot 2 of the 2-lot setup; see chain_cwrite_2lot_book",
    ),
    SeedRow(
        33,
        "chain_score_ce",
        "Option chain score: calls when all chain signals agree (top 5%), ATR trailing stop",
        Segment.OPTIONS,
        ("NIFTY",),
        StrategyStage.PAPER,
        CodeStatus.IMPLEMENTED,
        "D148 (real VIX 2021-22): beat 20/20 luck runs at 0.28/side: 280 trades 2021-26, "
        "Rs 354/trade, 40% win, PF 1.45, test (Jul 2025-) Rs 289 on 101; every year positive",
    ),
    SeedRow(
        34,
        "chain_score_2lot_book",
        "Option chain score 2-lot, lot 1: same entry, books at 2R",
        Segment.OPTIONS,
        ("NIFTY",),
        StrategyStage.PAPER,
        CodeStatus.IMPLEMENTED,
        "D148: with chain_score_2lot_trail = the study's 2-lot setup (atr+half2R): 280 "
        "trades, Rs 330/lot/trade, 40% win, PF 1.42, test Rs 247; switch both on for 2 lots",
    ),
    SeedRow(
        35,
        "chain_score_2lot_trail",
        "Option chain score 2-lot, lot 2: same entry, stop to entry at 2R, rides",
        Segment.OPTIONS,
        ("NIFTY",),
        StrategyStage.PAPER,
        CodeStatus.IMPLEMENTED,
        "D144: lot 2 of the 2-lot setup; see chain_score_2lot_book",
    ),
    SeedRow(
        36,
        "str_p02",
        "STR_P02 4H Supertrend + 30m MACD zero-line + VWAP, 1:4",
        Segment.OPTIONS,
        ("NIFTY",),
        StrategyStage.PAPER,
        CodeStatus.IMPLEMENTED,
        "D151 (trader's own): 187 trades 2021-26, unseen (Jul 2025-) Rs 434/trade on 50, PF "
        "1.44; older period only Rs 12/trade; calls lost Rs 20.5k, puts made Rs 44k",
    ),
    SeedRow(
        37,
        "str_p02_pe",
        "STR_P02 puts only, 1:4",
        Segment.OPTIONS,
        ("NIFTY",),
        StrategyStage.PAPER,
        CodeStatus.IMPLEMENTED,
        "D151: STR_P02 without calls (79 put trades, Rs 44k); chosen after seeing the data, "
        "so a hypothesis that paper has to confirm",
    ),
    SeedRow(
        38,
        "str_p04",
        "STR_P04 Daily EMA9/21 + 1H Supertrend flip + VWAP, 1:4",
        Segment.OPTIONS,
        ("NIFTY",),
        StrategyStage.PAPER,
        CodeStatus.IMPLEMENTED,
        "D151 (trader's own): 96 trades 2021-26, unseen Rs 462/trade on 30, PF 1.41, older "
        "Rs 166/trade; 2022-23 lost Rs 13k",
    ),
    SeedRow(
        39,
        "str_p01",
        "STR_P01 30m BB breakout + ADX + 15m EMA/volume/VWAP, 1:2",
        Segment.OPTIONS,
        ("NIFTY",),
        StrategyStage.PAPER,
        CodeStatus.IMPLEMENTED,
        "D151 (trader's own): 163 trades 2021-26, unseen Rs 254/trade on 44, PF 1.3, older "
        "Rs 70/trade; 3 of 6 years negative",
    ),
    SeedRow(
        40,
        "chain_skew_cwrite_ce_or",
        "Option chain: calls on high put skew, little call writing, swing trail, "
        "opening-range gate",
        Segment.OPTIONS,
        ("NIFTY",),
        StrategyStage.PAPER,
        CodeStatus.IMPLEMENTED,
        "D158: chain_skew_cwrite_ce, skipping days whose 09:15-09:44 range is under 0.45% "
        "of the open. 5 years: 161 trades, 60.9% win, PF 2.32, Rs 654/trade (ungated 288, "
        "55.6%, 2.01, Rs 435); median trade +420 vs +166; holds without its best 5 trades; "
        "best year 2026, the one year NIFTY fell. Gate threshold from the STR_P04 study, "
        "not re-tuned. Pre-registered test, 7 of 7 chain setups improved. Paper only.",
    ),
)

SEED_IDS = frozenset(r.id for r in SEED_ROWS)


def seed_row(strategy_id: str) -> SeedRow | None:
    return next((r for r in SEED_ROWS if r.id == strategy_id), None)
