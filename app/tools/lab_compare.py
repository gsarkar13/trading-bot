"""Backtest every lab strategy twice, on Flattrade's candles and on Fyers' candles, over
the same days, and compare (D105).

    sudo algo-tool lab_compare                       # all strategies, every common day
    sudo algo-tool lab_compare --ids paper           # just the paper strategies
    sudo algo-tool lab_compare --from 2026-06-01 --to 2026-12-08

The period is the days on which BOTH brokers have a full NIFTY session stored
(`algo-tool backfill` for Fyers, `algo-tool backfill_flattrade` for Flattrade), minus the
first 45 days, which are kept for the strategies' warm-up. Only the index and VIX candles
differ between the two runs; futures volume takes the run's own broker first and fills
gaps from the other (Flattrade has no expired futures); OI snapshots are shared.
If the data were identical, every strategy would show the same trades and the same P&L.
Writes reports/lab/compare_<from>_<to>.xlsx and .json. Run after 15:45 (takes a while).
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from sqlalchemy import Engine

from app.core.timeutil import IST, in_session, to_ist
from app.data.store import load_bars
from app.research.lab.runner import WARMUP_DAYS, StratResult

FULL_DAY = 370


def full_days(engine: Engine, source: str, a: dt.date | None, b: dt.date | None) -> set[dt.date]:
    n: dict[dt.date, int] = {}
    for x in load_bars(engine, "INDEX|NIFTY", "1m", source, a, b):
        if in_session(x.ts):
            d = to_ist(x.ts).date()
            n[d] = n.get(d, 0) + 1
    return {d for d, c in n.items() if c >= FULL_DAY}


MAX_GAP_DAYS = 5  # Fri -> Thu next week is a hole; a long weekend with holidays is not


def longest_run(days: list[dt.date]) -> list[dt.date]:
    """The longest stretch of sorted days with no gap over MAX_GAP_DAYS calendar days."""
    best: list[dt.date] = []
    cur: list[dt.date] = []
    for d in days:
        if cur and (d - cur[-1]).days > MAX_GAP_DAYS:
            cur = []
        cur.append(d)
        if len(cur) > len(best):
            best = list(cur)
    return best


def period(
    fy: set[dt.date], ft: set[dt.date], a: dt.date | None, b: dt.date | None
) -> tuple[dt.date, dt.date, list[dt.date]]:
    """The compared range and the days inside it that only one broker has."""
    common = sorted(fy & ft)
    if not common:
        raise SystemExit(
            "No day has a full NIFTY session from both brokers. Download first:\n"
            "  sudo algo-tool backfill_flattrade\n"
            "  sudo algo-tool backfill --from <day> --to <day>   (Fyers, after a Fyers login)"
        )
    if a is None:  # the longest unbroken stretch: a hole in one broker's history would
        # otherwise show up as "different trades" (D107)
        common = longest_run(common)
    start = max(a or common[0], common[0] + dt.timedelta(days=WARMUP_DAYS))
    end = min(b or common[-1], common[-1])
    if start > end:
        raise SystemExit(
            f"Both brokers overlap only {common[0]}..{common[-1]}: not enough for the "
            f"{WARMUP_DAYS}-day warm-up. Download more Flattrade or Fyers history."
        )
    one_side = sorted(d for d in (fy ^ ft) if start <= d <= end)
    return start, end, one_side


def _key(t: Any) -> tuple[str, str]:
    return (t.entry_at.isoformat(), t.direction)


def compare(ft: Sequence[StratResult], fy: Sequence[StratResult]) -> list[dict[str, Any]]:
    by_id = {r.sdef.id: r for r in fy}
    rows: list[dict[str, Any]] = []
    for a in ft:
        b = by_id.get(a.sdef.id)
        if b is None:
            continue
        ka, kb = {_key(t) for t in a.trades}, {_key(t) for t in b.trades}
        n = len(ka) + len(kb)
        same = len(ka & kb)
        rows.append(
            {
                "id": a.sdef.id,
                "bucket": a.sdef.bucket,
                "name": a.sdef.name,
                "trades_flattrade": a.all_.trades,
                "trades_fyers": b.all_.trades,
                "same_trades_pct": round(100 * 2 * same / n, 1) if n else 100.0,
                "only_flattrade": len(ka - kb),
                "only_fyers": len(kb - ka),
                "net_flattrade": round(a.all_.net),
                "net_fyers": round(b.all_.net),
                "net_diff": round(a.all_.net - b.all_.net),
                "win_flattrade": a.all_.win_rate,
                "win_fyers": b.all_.win_rate,
                "expectancy_flattrade": a.all_.expectancy,
                "expectancy_fyers": b.all_.expectancy,
                "verdict_flattrade": a.verdict,
                "verdict_fyers": b.verdict,
            }
        )
    rows.sort(key=lambda r: -abs(float(r["net_diff"])))
    return rows


def summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    if not rows:
        return {"strategies": 0}
    n = len(rows)
    tf = sum(r["trades_flattrade"] for r in rows)
    ty = sum(r["trades_fyers"] for r in rows)
    same_tr = sum(r["same_trades_pct"] * (r["trades_flattrade"] + r["trades_fyers"]) for r in rows)
    return {
        "strategies": n,
        "identical_trades": sum(1 for r in rows if r["only_flattrade"] == r["only_fyers"] == 0),
        "same_verdict": sum(1 for r in rows if r["verdict_flattrade"] == r["verdict_fyers"]),
        "trades_flattrade": tf,
        "trades_fyers": ty,
        "same_trades_pct": round(same_tr / (tf + ty), 1) if tf + ty else 100.0,
        "net_flattrade": sum(r["net_flattrade"] for r in rows),
        "net_fyers": sum(r["net_fyers"] for r in rows),
    }


def write_xlsx(path: Path, rows: list[dict[str, Any]], head: dict[str, Any]) -> None:
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Compare"
    for k, v in head.items():
        ws.append([k, json.dumps(v, default=str) if isinstance(v, (dict, list)) else v])
    ws.append([])
    cols = list(rows[0]) if rows else []
    ws.append(cols)
    hdr = ws.max_row
    for c in ws[hdr]:
        c.font = Font(bold=True)
    amber = PatternFill("solid", fgColor="FFF2CC")
    for r in rows:
        ws.append([r[c] for c in cols])
        if r["same_trades_pct"] < 90 or r["verdict_flattrade"] != r["verdict_fyers"]:
            for c in ws[ws.max_row]:
                c.fill = amber
    ws.freeze_panes = f"B{hdr + 1}"
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - reads the server DB
    from app.config.loader import REPO_ROOT, load_config
    from app.db.session import make_engine
    from app.research.dataset import BROKER_SOURCES
    from app.research.lab.catalog import full_catalog
    from app.research.lab.runner import run_lab

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--ids", default="all", help="all, paper, research, sideways or ids")
    ap.add_argument("--from", dest="a", type=dt.date.fromisoformat, default=None)
    ap.add_argument("--to", dest="b", type=dt.date.fromisoformat, default=None)
    args = ap.parse_args(argv)
    cfg = load_config()
    engine = make_engine(cfg.database.url, cfg.database.sqlite_busy_timeout_ms)
    fy = full_days(engine, "fyers_hist", None, None)
    ft = full_days(engine, "flattrade_hist", None, None)
    print(f"Full NIFTY days stored: Fyers {len(fy)}, Flattrade {len(ft)}, both {len(fy & ft)}")
    a, b, one_side = period(fy, ft, args.a, args.b)
    cat = full_catalog(cfg)
    ids = [x.strip() for x in args.ids.split(",") if x.strip()]
    defs = [d for d in cat if "all" in ids or d.id in ids or d.bucket in ids]
    print(
        f"Comparing {len(defs)} strategies, {a} .. {b}"
        + (f"; days only one broker has: {len(one_side)}" if one_side else "")
    )

    def progress(src: str) -> Any:
        def p(i: int, n: int, name: str) -> None:
            if i % 10 == 0:
                print(f"  {src}: {i}/{n} {name}", flush=True)

        return p

    res_ft, _meta = run_lab(
        engine, cfg, defs, a, b, progress("flattrade"), BROKER_SOURCES["flattrade"]
    )
    res_fy, _ = run_lab(engine, cfg, defs, a, b, progress("fyers"), BROKER_SOURCES["fyers"])
    rows = compare(res_ft, res_fy)
    head = {
        "from": a.isoformat(),
        "to": b.isoformat(),
        "days_only_one_broker": [d.isoformat() for d in one_side],
        **summary(rows),
        "made": dt.datetime.now(IST).isoformat(timespec="seconds"),
    }
    out = REPO_ROOT / "reports" / "lab" / f"compare_{a}_{b}"
    write_xlsx(out.with_suffix(".xlsx"), rows, head)
    out.with_suffix(".json").write_text(
        json.dumps({"summary": head, "rows": rows}, default=str, indent=1), encoding="utf-8"
    )
    s = head
    print(
        f"\n{s['strategies']} strategies: identical trades in {s['identical_trades']}, "
        f"same verdict in {s['same_verdict']}; trades Flattrade {s['trades_flattrade']} vs "
        f"Fyers {s['trades_fyers']} ({s['same_trades_pct']}% the same); "
        f"net ₹{s['net_flattrade']:,} vs ₹{s['net_fyers']:,}"
    )
    print("\nBiggest differences (net ₹, Flattrade vs Fyers):")
    for r in rows[:15]:
        print(
            f"  {r['id']:32} {r['net_flattrade']:>9,} vs {r['net_fyers']:>9,}  "
            f"trades {r['trades_flattrade']}/{r['trades_fyers']} "
            f"({r['same_trades_pct']}% same)  {r['verdict_flattrade']} / {r['verdict_fyers']}"
        )
    print(f"\nSpreadsheet: reports/lab/{out.name}.xlsx")
    return 0


if __name__ == "__main__":
    sys.exit(main())
