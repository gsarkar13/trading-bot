"""The strategy lab's spreadsheet: Ranking, Read me, Monthly, Trades, Strategies."""

# ruff: noqa: E501  (the Read-me sheet's explanations are long sentences on purpose)

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from app.core.timeutil import to_ist
from app.research.lab.runner import Metrics, StratResult, leg_of, net_1lot, ranked

BUCKET = {"paper": "Paper", "sideways": "Paper + sideways filter"}

VERDICT_FILL = {
    "Candidate": "C6EFCE",
    "Marginal": "FFF2CC",
    "Unstable": "FCE4D6",
    "Collapsed": "F8CBAD",
    "Reject": "F4CCCC",
    "Not enough trades": "E7E6E6",
}
HEAD = Font(bold=True, color="FFFFFF")
HEAD_FILL = PatternFill("solid", fgColor="1F3864")


def _pct(x: float | None) -> float | None:
    return None if x is None else round(x * 100, 1)


def _m(prefix: str, m: Metrics) -> dict[str, Any]:
    return {
        f"{prefix} trades": m.trades,
        f"{prefix} trades/day": m.trades_per_day,
        f"{prefix} win %": _pct(m.win_rate),
        f"{prefix} avg win ₹": m.avg_win,
        f"{prefix} avg loss ₹": m.avg_loss,
        f"{prefix} reward:risk": m.reward_risk,
        f"{prefix} profit factor": m.profit_factor,
        f"{prefix} expectancy ₹/trade": m.expectancy,
        f"{prefix} net ₹": m.net,
        f"{prefix} max drawdown ₹": m.max_drawdown,
    }


def _sheet(ws: Any, rows: list[dict[str, Any]], widths: dict[str, int] | None = None) -> None:
    if not rows:
        ws.append(["(nothing)"])
        return
    cols = list(rows[0])
    ws.append(cols)
    for c in ws[1]:
        c.font, c.fill = HEAD, HEAD_FILL
        c.alignment = Alignment(wrap_text=True, vertical="top")
    for r in rows:
        ws.append([r.get(c) for c in cols])
    ws.freeze_panes = "D2" if len(cols) > 6 else "A2"
    ws.auto_filter.ref = ws.dimensions
    for i, c in enumerate(cols, start=1):
        ws.column_dimensions[get_column_letter(i)].width = (widths or {}).get(
            c, max(10, min(28, len(c) + 2))
        )


def write_report(path: Path, results: Sequence[StratResult], meta: dict[str, Any]) -> Path:
    wb = Workbook()
    rank = ranked(results)
    # --- Ranking
    ws = wb.active
    assert ws is not None
    ws.title = "Ranking"
    rows = [_rank_row(i, r) for i, r in enumerate(rank, start=1)]
    _ranking(ws, rows)
    # --- Paper: the paper strategies on their own, with the gate's baseline
    paper = [r for r in rank if r.sdef.bucket == "paper"]
    if paper:
        ps = wb.create_sheet("Paper")
        prow = [_rank_row(i, r) for i, r in enumerate(paper, start=1)]
        base = next((r for r in rank if r.sdef.id == "pdh_pdl_breakout"), None)
        if base is not None:
            prow.append({**_rank_row(0, base), "Rank": "baseline"})
        _ranking(ps, prow)
        together = meta.get("paper_combined") or {}
        if together:
            ps.append([])
            ps.append(["All paper strategies TOGETHER (1 lot each, every trade taken)"])
            ps.cell(ps.max_row, 1).font = Font(bold=True)
            labels = {
                "strategies": "Strategies",
                "trades": "Trades",
                "days_traded": "Days with a trade",
                "net": "Net ₹ (after charges)",
                "winning_days": "Winning days",
                "losing_days": "Losing days",
                "worst_day": "Worst day ₹",
                "best_day": "Best day ₹",
                "max_drawdown": "Worst drawdown ₹",
                "max_positions_at_once": "Most positions open at once",
                "max_premium_at_once": "Most premium tied up at once ₹",
                "capital_needed": "Capital needed (largest of the rules below) ₹",
                "capital_configured": "Capital configured ₹",
            }
            for k, label in labels.items():
                ps.append(["", label, together.get(k)])
            for k, v in (together.get("capital_by_rule") or {}).items():
                ps.append(["", f"  capital for {k} ₹", v])
    _rest(wb, rank, meta)
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return path


def _rank_row(i: int, r: StratResult) -> dict[str, Any]:
    return {
        "Rank": i,
        "Verdict": r.verdict,
        "Bucket": BUCKET.get(r.sdef.bucket, "Research"),
        "Strategy": r.sdef.name,
        "Why": "; ".join(r.reasons),
        "Family": r.sdef.family,
        "Score (₹/trade, unseen, adjusted)": r.score,
        **_m("Unseen", r.oos),
        **_m("Older", r.is_),
        "All trades": r.all_.trades,
        "All trades/day": r.all_.trades_per_day,
        "All win %": _pct(r.all_.win_rate),
        "All net ₹": r.all_.net,
        "All charges ₹": r.all_.charges,
        "Real option prices %": round(100 * r.all_.real_priced / r.all_.trades)
        if r.all_.trades
        else None,
        "Target hit %": _pct(r.all_.target_hit_rate),
        "Avg R (index)": r.all_.avg_r,
        "Max losing streak": r.all_.max_loss_streak,
        "Best trade ₹": r.all_.best,
        "Worst trade ₹": r.all_.worst,
        "Signals": r.signals,
        "Live strategy": "yes" if r.sdef.production else "",
        "Id": r.sdef.id,
    }


def _ranking(ws: Any, rows: list[dict[str, Any]]) -> None:
    _sheet(ws, rows, {"Strategy": 42, "Why": 70, "Family": 26})
    for row in ws.iter_rows(min_row=2, max_row=ws.max_row):
        v = str(row[1].value)
        if v in VERDICT_FILL:
            row[1].fill = PatternFill("solid", fgColor=VERDICT_FILL[v])
        row[4].alignment = Alignment(wrap_text=True, vertical="top")


def _rest(wb: Any, rank: list[StratResult], meta: dict[str, Any]) -> None:
    # --- Read me
    rm = wb.create_sheet("Read me")
    notes = [
        (
            "What this is",
            "Backtest of every selected strategy on stored NIFTY 1-minute history, through the platform's own backtester.",
        ),
        (
            "Period",
            f"{meta.get('from')} to {meta.get('to')} ({meta.get('trading_days')} trading days).",
        ),
        ("Older period (in-sample)", str(meta.get("in_sample"))),
        (
            "Unseen period (out-of-sample)",
            f"{meta.get('out_of_sample')} - from {meta.get('out_of_sample_from')}, "
            f"{meta.get('out_of_sample_note', 'fixed before any data was studied (D39)')}.",
        ),
        (
            "How it is ranked",
            "On the UNSEEN period only: ₹ per trade after charges, discounted when there are few trades (<60) or when the older period disagrees. Verdicts: Candidate = profitable in both periods with profit factor >= 1.2; Marginal = small edge; Unstable = profitable only in the unseen period; Collapsed = worked on older data, lost on unseen; Reject = loses money; Not enough trades = fewer than 15 unseen trades.",
        ),
        (
            "Buckets",
            "Paper = the strategies on paper trading (EMA200 reversal with a 1-minute pullback entry in three volume versions, PDH/PDL reversal at the 15m close and with the 1-minute pullback entry, Pivot R1/S1 15m, Narrow CPR 15m, Camarilla H4/L4 5m, EMA 9/21 15m); the 'Paper' sheet ranks them on their own next to the PDH/PDL breakout baseline they must beat. Research = every other strategy.",
        ),
        (
            "P&L is MODELLED",
            "Each trade's option (ATM, nearest weekly expiry) is priced from its real 1-minute candles where known (column Prices = real: recorded by the engine, or the free 5-year NIFTY history once checked against Fyers), otherwise repriced with Black-Scholes from the index move, IV from India VIX; half-spread and slippage are added either way. 1 lot, all charges (brokerage, STT, exchange, SEBI, GST, stamp) included. Real fills can differ; paper trading measures that.",
        ),
        (
            "Fill rules",
            "Signal on a candle close, entry at the next 1-minute open; stop checked before target inside a candle; a gap beyond the stop exits at the open; entries 09:30-14:45; square-off 15:10; one open trade at a time; daily trade limit and cooldown as configured.",
        ),
        (
            "Caution: luck",
            "Testing ~100 strategies on the same data guarantees some look good by chance. Trust a strategy only if it is a Candidate here AND then holds up in paper trading (the 40-trade gate) before any real money.",
        ),
        (
            "Columns",
            "win % = share of trades with net P&L > 0; reward:risk = average win / average loss (₹); profit factor = gross wins / gross losses; expectancy = average ₹ per trade; max drawdown = worst peak-to-trough of the running total; Avg R = average result in units of the initial index risk.",
        ),
        (
            "Generated",
            dt.datetime.now(dt.UTC)
            .astimezone(dt.timezone(dt.timedelta(hours=5, minutes=30)))
            .strftime("%Y-%m-%d %H:%M IST"),
        ),
    ]
    rm.append(["Item", "Explanation"])
    for c in rm[1]:
        c.font, c.fill = HEAD, HEAD_FILL
    for k, v in notes:
        rm.append([k, v])
    rm.column_dimensions["A"].width, rm.column_dimensions["B"].width = 28, 120
    # --- Data (D145): what the run's data held
    cov = meta.get("data_coverage") or {}
    if cov or meta.get("pricing_notes"):
        ds_ = wb.create_sheet("Data")
        ds_.append(["Item", "Value"])
        for c in ds_[1]:
            c.font, c.fill = HEAD, HEAD_FILL
        if meta.get("half_spread") is not None:
            ds_.append(["option half-spread (points per side)", meta["half_spread"]])
        for k, v in cov.items():
            ds_.append([k.replace("_", " "), v])
        for k, v in (meta.get("pricing_notes") or {}).items():
            ds_.append([f"pricing: {k.replace('_', ' ')}", v])
        ds_.column_dimensions["A"].width, ds_.column_dimensions["B"].width = 48, 16
    for row in rm.iter_rows(min_row=2):
        row[1].alignment = Alignment(wrap_text=True, vertical="top")
        row[0].font = Font(bold=True)
    # --- Monthly
    months = sorted({m for r in rank for m in r.monthly})
    mo = wb.create_sheet("Monthly")
    _sheet(
        mo,
        [
            {
                "Strategy": r.sdef.name,
                "Verdict": r.verdict,
                **{m: r.monthly.get(m) for m in months},
                "Total ₹": r.all_.net,
            }
            for r in rank
        ],
        {"Strategy": 42},
    )
    # --- Trades
    tr = wb.create_sheet("Trades")
    trows = []
    oos_from = meta.get("out_of_sample_from", "9999-12-31")
    for r in rank:
        for t in r.trades:
            leg = leg_of(t)
            d = to_ist(t.entry_at)
            trows.append(
                {
                    "Strategy": r.sdef.name,
                    "Period": "unseen" if d.date().isoformat() >= oos_from else "older",
                    "Date": d.date().isoformat(),
                    "Entry time": d.strftime("%H:%M"),
                    "Direction": "CE (up)" if t.direction == "LONG_CE" else "PE (down)",
                    "NIFTY entry": round(t.entry, 2),
                    "NIFTY stop": round(t.stop, 2),
                    "NIFTY target": None if t.target is None else round(t.target, 2),
                    "Exit time": None if t.exit_at is None else to_ist(t.exit_at).strftime("%H:%M"),
                    "NIFTY exit": None if t.exit is None else round(t.exit, 2),
                    "Exit reason": t.exit_reason,
                    "R": round(t.r_multiple, 2) if t.exit is not None else None,
                    "Option": None
                    if leg is None
                    else f"{int(leg.strike)} {leg.option_type} {leg.expiry}",
                    "Premium in": None if leg is None else leg.entry_premium,
                    "Premium out": None if leg is None else leg.exit_premium,
                    "Charges ₹": None if leg is None else round(leg.charges_1lot, 2),
                    "Net ₹ (1 lot)": None if net_1lot(t) is None else round(net_1lot(t) or 0, 2),
                    "Prices": "real" if t.real is not None else "model",
                }
            )
    _sheet(tr, trows, {"Strategy": 42})
    # --- Strategies
    st = wb.create_sheet("Strategies")
    _sheet(
        st,
        [
            {
                "Id": r.sdef.id,
                "Bucket": BUCKET.get(r.sdef.bucket, "Research"),
                "Name": r.sdef.name,
                "Family": r.sdef.family,
                "Rule": r.sdef.description,
                "Settings": ", ".join(
                    f"{k}={v}" for k, v in r.sdef.params.items() if not isinstance(v, dict)
                ),
                "Rejected signals": ", ".join(f"{k} {v}" for k, v in r.rejected.most_common(4)),
            }
            for r in rank
        ],
        {"Name": 42, "Rule": 70, "Settings": 50, "Rejected signals": 50},
    )
