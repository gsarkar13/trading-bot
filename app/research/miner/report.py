"""The miner's spreadsheet and its machine-readable survivor list (D126)."""

# ruff: noqa: E501  (the Read-me sheet's explanations are long sentences on purpose)

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

HEAD = Font(bold=True, color="FFFFFF")
HEAD_FILL = PatternFill("solid", fgColor="1F3864")
LEVEL_FILL = {"B": "C6EFCE", "A": "FFF2CC"}

READ_ME = [
    (
        "What this is",
        "Every candle formation and every close through a level on NIFTY over the whole history (5, 15, 30 and 60-minute candles), with the level it happened at and its context, traded with each exit and priced with the real 1-minute option candles (at-the-money, the week's expiry; on an expiry day next week's contract where its real candles are held, otherwise no trade), after charges and slippage. One lot = today's 65 units in every year.",
    ),
    (
        "A setup",
        "timeframe | formation | level | condition. Level '*' = anywhere; condition '*' = always, or one context condition (trend, RSI zone, ADX, time of day, volume, VIX, gap, MACD, average price) or a day type.",
    ),
    (
        "Day types",
        "Trading days left to that week's expiry: Expiry (0), Day4 (1, Monday now), Day3 (2, Friday), Day2 (3, Thursday), Day1 (4, Wednesday). Holidays and the Thursday-to-Tuesday switch are taken from NSE's expiry list.",
    ),
    (
        "Exits",
        "fixedXR = fixed target (for comparison only). swing / ema20 / vwap trail after +1R; atr = chandelier from the start. '+halfXR' = 2 lots: one booked at XR, the stop moves to entry, the other trails. Rupees are per lot (2-lot results averaged).",
    ),
    (
        "Periods",
        "Discovery (until 30 Jun 2024) finds setups; Validation (Jul 2024 - Jun 2025) confirms them; Test (from Jul 2025) is looked at only for setups that passed both. Ranking uses validation + test only.",
    ),
    (
        "Level A",
        "Profit after charges in all three periods, profit factor >= 1.3, >= 60 trades, profitable in at least 4 of the 5 years, worst drawdown <= an average year's profit. May go to paper trading.",
    ),
    ("Level B", "Level A and >= 60% winning trades."),
    (
        "Search size",
        "Many setups were tried; some pass by luck. 'tested' in the Summary sheet says how many. Paper trading (forward test) is the final judge before any real money.",
    ),
]


def _sheet(ws: Any, rows: list[dict[str, Any]], fill_key: str | None = None) -> None:
    if not rows:
        ws.append(["(none)"])
        return
    cols = list(rows[0].keys())
    ws.append(cols)
    for c in ws[1]:
        c.font, c.fill = HEAD, HEAD_FILL
        c.alignment = Alignment(wrap_text=True, vertical="top")
    for r in rows:
        ws.append([r.get(c) for c in cols])
        if fill_key and r.get(fill_key) in LEVEL_FILL:
            for c in ws[ws.max_row]:
                c.fill = PatternFill("solid", fgColor=LEVEL_FILL[r[fill_key]])
    for i, c in enumerate(cols, 1):
        ws.column_dimensions[get_column_letter(i)].width = max(10, min(28, len(c) + 2))
    ws.freeze_panes = "A2"


def write(path: Path, summary: dict[str, Any], ev: dict[str, Any]) -> Path:
    wb = Workbook()
    ws = wb.create_sheet("Summary", 0)
    del wb[wb.sheetnames[1]]
    for k, v in summary.items():
        ws.append([k, json.dumps(v) if isinstance(v, (dict, list)) else v])
    ws.column_dimensions["A"].width = 34
    ws.column_dimensions["B"].width = 90
    surv = ev["survivors"]
    _sheet(wb.create_sheet("1 lot"), [s.row() for s in surv if s.lots == 1], "level")
    _sheet(wb.create_sheet("2 lots"), [s.row() for s in surv if s.lots == 2], "level")
    dt_rows, yr_rows = [], []
    for s in surv:
        name = f"{s.key} / {s.variant}"
        for k, st in sorted(s.day_types.items()):
            dt_rows.append({"setup": name, "day_type": k, **st.row()})
        for k, st in sorted(s.years.items()):
            yr_rows.append({"setup": name, "year": k, **st.row()})
    _sheet(wb.create_sheet("Day types"), dt_rows)
    _sheet(wb.create_sheet("Years"), yr_rows)
    _sheet(wb.create_sheet("Exits overall"), ev["exits"])
    _sheet(wb.create_sheet("Formations"), ev["patterns"])
    rm = wb.create_sheet("Read me")
    for k, v in READ_ME:
        rm.append([k, v])
        rm.cell(rm.max_row, 2).alignment = Alignment(wrap_text=True, vertical="top")
    rm.column_dimensions["A"].width = 16
    rm.column_dimensions["B"].width = 120
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return path


def specs(ev: dict[str, Any]) -> list[dict[str, Any]]:
    """Survivors as data, for turning into strategies later (D126 phase 3)."""
    out = []
    for s in ev["survivors"]:
        tf, pattern, loc, ctx = s.key.split("|")
        out.append(
            {
                "key": s.key,
                "timeframe_min": int(tf[:-1]),
                "formation": pattern,
                "at_level": None if loc == "*" else loc,
                "condition": None if ctx == "*" else ctx,
                "exit": s.variant,
                "lots": s.lots,
                "level": s.level,
                "good_day_types": [
                    k for k, st in sorted(s.day_types.items()) if st.n >= 8 and st.exp > 0
                ],
                "stats": s.row(),
            }
        )
    return out
