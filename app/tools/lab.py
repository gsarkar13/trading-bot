"""Strategy lab: backtest many strategies on stored NIFTY history -> spreadsheet.

    python -m app.tools.lab list
    python -m app.tools.lab run --ids all --from 2025-12-01 --to 2026-12-02
    python -m app.tools.lab run --ids orb15_r2,supertrend_10_3_5m
    python -m app.tools.lab run --ids paper        (the six paper strategies + nothing else)
    python -m app.tools.lab run --ids paper,pdh_pdl_breakout   (... and the baseline)
    python -m app.tools.lab run --ids paper,sideways  (each paper strategy with and without
                                                       the sideways filter, D91)
    python -m app.tools.lab run --ids priceaction  (the candle + volume strategies, D108)
    python -m app.tools.lab run --ids all --source flattrade   (only Flattrade's candles, D105;
                                                       `fyers` likewise; default: both brokers)
    python -m app.tools.lab run --ids chain        (the option-chain strategies, D145)
    python -m app.tools.lab run --ids custom       (the trader's STR_P01-P04, P09, D150)
    python -m app.tools.lab run --ids all --from 2021-11-17 --half-spread 0.28 \
        --unseen-from 2025-07-01                     (5 years on the laptop at the measured
                                                       spread, unseen from Jul 2025, D147)

With the trusted 5-year option history (server, laptop) the chain and OI come from it, the
options' volume stands in before futures candles exist (Dec 2025), and with the Day0 store
(laptop) expiry days trade next week's real prices or not at all (D145); the "Data" sheet
says what the run had.

Writes reports/lab/lab_<from>_<to>_<stamp>.xlsx (+ a .json summary) and keeps progress in
data/lab/status.json, which the Backtest tab reads. Read-only on the trading database.
Run outside market hours on the server (the Backtest tab queues it until 15:45).
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import time
from typing import Any

from app.config.loader import REPO_ROOT, load_config
from app.core.timeutil import IST
from app.research.lab.catalog import full_catalog
from app.research.lab.excel import write_report
from app.research.lab.runner import StratResult, ranked, run_lab

STATUS = REPO_ROOT / "data" / "lab" / "status.json"
OUT = REPO_ROOT / "reports" / "lab"


def write_status(**kw: Any) -> None:
    STATUS.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATUS.with_suffix(".tmp")
    tmp.write_text(json.dumps(kw, default=str), encoding="utf-8")
    os.replace(tmp, STATUS)


def summary_rows(results: list[StratResult], top: int = 15) -> list[dict[str, Any]]:
    out = []
    for i, r in enumerate(ranked(results)[:top], start=1):
        out.append(_row(i, r))
    return out


def _row(i: int, r: StratResult) -> dict[str, Any]:
    o = r.oos
    return {
        "rank": i,
        "id": r.sdef.id,
        "bucket": r.sdef.bucket,
        "name": r.sdef.name,
        "verdict": r.verdict,
        "why": r.reasons,
        "oos_trades": o.trades,
        "oos_trades_per_day": o.trades_per_day,
        "oos_win_rate": o.win_rate,
        "oos_reward_risk": o.reward_risk,
        "oos_profit_factor": o.profit_factor,
        "oos_expectancy": o.expectancy,
        "oos_net": o.net,
        "is_expectancy": r.is_.expectancy,
        "all_net": r.all_.net,
        "all_trades": r.all_.trades,
    }


def select_defs(cfg: Any, ids: list[str]) -> list[Any]:
    """Catalog entries for ids and group names ('all', 'paper', 'custom', ...)."""
    from app.research.lab.catalog import price_action_defs

    cat = full_catalog(cfg)
    pa_ids = {d.id for d in price_action_defs()}
    groups = {
        "all": cat,
        **{
            b: [d for d in cat if d.bucket == b]
            for b in ("paper", "research", "sideways", "chain", "custom")
        },
        "priceaction": [d for d in cat if d.id in pa_ids],  # candle + volume ideas (D108)
    }
    want = {d.id for g in ids if g in groups for d in groups[g]} | set(ids)
    unknown = set(ids) - {d.id for d in cat} - set(groups)
    if unknown:
        raise SystemExit(f"unknown strategy ids: {', '.join(sorted(unknown))}")
    return [d for d in cat if d.id in want]


def run(
    ids: list[str],
    a: dt.date,
    b: dt.date,
    job: str = "",
    source: str = "all",
    half_spread: float | None = None,
    unseen_from: dt.date | None = None,
) -> dict[str, Any]:
    from app.db.session import make_engine
    from app.research.dataset import BROKER_SOURCES

    cfg = load_config()
    defs = select_defs(cfg, ids)
    t0 = time.monotonic()
    started = dt.datetime.now(IST).isoformat(timespec="seconds")

    def progress(i: int, n: int, name: str) -> None:
        write_status(
            state="running",
            job=job,
            done=i,
            total=n,
            current=name,
            started=started,
            elapsed_s=round(time.monotonic() - t0),
        )

    write_status(
        state="running", job=job, done=0, total=len(defs), current="loading data", started=started
    )
    engine = make_engine(cfg.database.url, cfg.database.sqlite_busy_timeout_ms)
    results, meta = run_lab(
        engine, cfg, defs, a, b, progress, BROKER_SOURCES[source], half_spread, unseen_from
    )
    meta["source"] = source
    stamp = dt.datetime.now(IST).strftime("%Y%m%d_%H%M")
    tag = "" if source == "all" else f"_{source}"
    if half_spread is not None:
        tag += f"_hs{half_spread:g}"
    if unseen_from is not None:
        tag += f"_unseen{unseen_from:%Y%m}"
    xlsx = OUT / f"lab_{meta['from']}_{meta['to']}{tag}_{stamp}.xlsx"
    write_report(xlsx, results, meta)
    summ = {
        "job": job,
        "file": xlsx.name,
        "meta": meta,
        "strategies": len(results),
        "verdicts": {
            v: sum(1 for r in results if r.verdict == v) for v in {r.verdict for r in results}
        },
        "top": summary_rows(results),
        "paper_combined": meta.get("paper_combined") or {},
        # the paper strategies on their own, plus the PDH/PDL baseline they must beat
        "paper": [
            _row(i, r)
            for i, r in enumerate(
                [r for r in ranked(results) if r.sdef.bucket == "paper"]
                + [r for r in results if r.sdef.id == "pdh_pdl_breakout"],
                start=1,
            )
        ],
        "chain": [
            _row(i, r)
            for i, r in enumerate([r for r in ranked(results) if r.sdef.bucket == "chain"], 1)
        ],
        "custom": [
            _row(i, r)
            for i, r in enumerate([r for r in ranked(results) if r.sdef.bucket == "custom"], 1)
        ],
        "rows": [_row(i, r) for i, r in enumerate(ranked(results), start=1)],
        "finished": dt.datetime.now(IST).isoformat(timespec="seconds"),
        "elapsed_s": round(time.monotonic() - t0),
    }
    xlsx.with_suffix(".json").write_text(json.dumps(summ, default=str, indent=1), encoding="utf-8")
    write_status(
        state="done",
        job=job,
        done=len(defs),
        total=len(defs),
        current="",
        started=started,
        elapsed_s=summ["elapsed_s"],
        file=xlsx.name,
    )
    return summ


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    r = sub.add_parser("run")
    r.add_argument(
        "--ids",
        default="all",
        help="'all', 'paper', 'chain', 'custom', 'research', 'sideways', 'priceaction' or "
        "comma-separated ids",
    )
    r.add_argument(
        "--half-spread",
        type=float,
        default=None,
        help="option half-spread in points per side (default: config; measured: "
        "algo-tool spread_check)",
    )
    r.add_argument("--from", dest="a", type=dt.date.fromisoformat, default=None)
    r.add_argument("--to", dest="b", type=dt.date.fromisoformat, default=None)
    r.add_argument("--job", default="")
    r.add_argument("--source", choices=("all", "fyers", "flattrade"), default="all")
    r.add_argument(
        "--unseen-from",
        type=dt.date.fromisoformat,
        default=None,
        help="start of the unseen (out-of-sample) period for this run; default: config "
        "(5-year runs: 2025-07-01, as the studies, D147)",
    )
    a = ap.parse_args(argv)
    if a.cmd == "run" and a.half_spread is not None and a.half_spread < 0:
        ap.error("--half-spread must be 0 or more")
    if a.cmd == "list":
        for d in full_catalog(load_config()):
            print(f"{d.id:32} {d.bucket:9} {d.family:34} {d.name}")
        return 0
    today = dt.datetime.now(IST).date()
    b = a.b or today - dt.timedelta(days=1)
    start = a.a or b - dt.timedelta(days=400)
    try:
        s = run(
            [x.strip() for x in a.ids.split(",") if x.strip()],
            start,
            b,
            a.job,
            a.source,
            a.half_spread,
            a.unseen_from,
        )
    except Exception as e:
        write_status(state="failed", job=a.job, error=f"{type(e).__name__}: {e}")
        raise
    print(
        json.dumps(
            {k: v for k, v in s.items() if k not in ("top", "rows", "chain", "custom")},
            default=str,
            indent=1,
        )
    )
    for row in s.get("chain", []):
        print(
            f"  chain {row['verdict']:<18} {row['name']}  "
            f"(unseen ₹{row['oos_expectancy']}/trade, {row['oos_trades']} trades; "
            f"all {row['all_trades']} trades, ₹{row['all_net']})"
        )
    for row in s.get("custom", []):
        print(
            f"  custom {row['verdict']:<18} {row['name']}  "
            f"(unseen ₹{row['oos_expectancy']}/trade, {row['oos_trades']} trades; "
            f"all {row['all_trades']} trades, ₹{row['all_net']})"
        )
    for row in s["top"][:10]:
        print(
            f"{row['rank']:>3}. {row['verdict']:<18} {row['name']}  "
            f"(unseen ₹{row['oos_expectancy']}/trade, {row['oos_trades']} trades)"
        )
    print(f"\nSpreadsheet: reports/lab/{s['file']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
