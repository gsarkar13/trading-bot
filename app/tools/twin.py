"""Twin test: the live engine against the backtester on the stored history.

    python -m app.tools.twin                          (the unseen period to yesterday)
    python -m app.tools.twin --from 2025-12-18 --to 2026-12-03
    python -m app.tools.twin --strategies ema9_21_15m,pivot_cpr_15m

Runs every day of the range through the real engine (PAPER, simulated clock) and through
the backtester, then matches their trades one by one. Writes
reports/twin/twin_<from>_<to>.json (summary + every difference) and .csv (one row per
difference). Read-only on the trading database; the engine side uses a scratch database.
About 3-4 seconds per trading day; run it outside market hours.

Exit code 0 when every compared trade matches, 1 when there are differences.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys

from app.config.loader import REPO_ROOT, load_config
from app.core.timeutil import IST


def main(argv: list[str] | None = None) -> int:
    from app.core.logsetup import setup_logging
    from app.db.session import make_engine
    from app.research.dataset import load_dataset
    from app.research.twin import U, run_twin, write_report

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--from", dest="a", type=dt.date.fromisoformat)
    ap.add_argument("--to", dest="b", type=dt.date.fromisoformat)
    ap.add_argument("--strategies", help="comma-separated ids (default: all configured)")
    ap.add_argument("--step", type=float, default=2.0, help="index points between ticks")
    ap.add_argument("--keep-spread-check", action="store_true")
    a = ap.parse_args(argv)
    setup_logging(None)
    cfg = load_config()
    today = dt.datetime.now(IST).date()
    b = a.b or today - dt.timedelta(days=1)
    start = a.a or cfg.research.out_of_sample_from or b - dt.timedelta(days=90)
    db = make_engine(cfg.database.url, cfg.database.sqlite_busy_timeout_ms)
    ds = load_dataset(
        db,
        (U,),
        start - dt.timedelta(days=45),  # warm-up, as the lab does
        b,
        with_options=False,
        on_expiry_day=cfg.contracts.nifty_expiry_day,
    )
    if not ds.per_underlying[U].bars:
        print("No NIFTY candles stored for this range: run the backfill first.")
        return 2
    ids = [x.strip() for x in a.strategies.split(",")] if a.strategies else None

    def progress(s: str) -> None:
        print(s, flush=True)

    rep = run_twin(
        cfg,
        ds,
        start,
        b,
        ids,
        step=a.step,
        progress=progress,
        keep_spread_check=a.keep_spread_check,
    )
    j, c = write_report(rep, REPO_ROOT / "reports" / "twin")
    s = rep.summary()
    print(json.dumps({k: s[k] for k in ("compared", "matched", "match_pct", "categories")}))
    for sid, v in rep.per_strategy.items():
        print(
            f"  {sid:<28} engine {v['engine_trades']:>4} / backtest {v['backtest_trades']:>4}"
            f"  matched {v['matched']:>4}"
            f"   ₹{v['engine_net']:>10,.0f} vs ₹{v['backtest_net']:>10,.0f}"
        )
    print(f"Report: {j}\n        {c}")
    return 0 if not rep.problems else 1


if __name__ == "__main__":
    sys.exit(main())
