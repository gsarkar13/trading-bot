"""Day1-Day10 study (D152): which strategy works on which day of the two-week contract
cycle, calls and puts apart, and how steady it is week by week, month by month and year
by year. Laptop (or the server after hours):

    python -m app.tools.day0_import --next-week      (once: next week's real prices)
    python -m app.tools.daycycle --ids all --from 2021-11-17 --half-spread 0.28 \\
        --unseen-from 2025-07-01

Writes reports/daycycle/daycycle_<from>_<to>_<stamp>.xlsx and .json: "Plans" (each
strategy's days chosen on older data, judged on the unseen period), "Days (all
strategies)", "Strategy x day" and "Plan by year".
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys

from app.config.loader import REPO_ROOT, load_config
from app.core.timeutil import IST

OUT = REPO_ROOT / "reports" / "daycycle"


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - thin CLI
    from app.db.session import make_engine
    from app.research.lab import daycycle as dc
    from app.tools.lab import select_defs
    from app.tools.mine import refused

    ap = argparse.ArgumentParser(
        prog="daycycle", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--ids", default="all", help="as `lab run --ids` (all, paper, custom, ...)")
    ap.add_argument("--from", dest="a", type=dt.date.fromisoformat, default=dt.date(2021, 11, 17))
    ap.add_argument("--to", dest="b", type=dt.date.fromisoformat, default=None)
    ap.add_argument("--unseen-from", type=dt.date.fromisoformat, default=dt.date(2025, 7, 1))
    ap.add_argument("--half-spread", type=float, default=None)
    ap.add_argument("--on-server", action="store_true", help="allow it on the trading server")
    a = ap.parse_args(argv)
    cfg = load_config()
    now = dt.datetime.now(IST)
    why = refused(cfg.instance.instance_role.value, a.on_server, now)
    if why:
        print(why)
        return 2
    defs = select_defs(cfg, [x.strip() for x in a.ids.split(",") if x.strip()])
    b = a.b or now.date() - dt.timedelta(days=1)
    engine = make_engine(cfg.database.url, cfg.database.sqlite_busy_timeout_ms)

    def progress(i: int, n: int, s: str) -> None:
        if i % 10 == 0 or i == n:
            print(f"  {i}/{n} {s}", flush=True)

    res = dc.run(engine, cfg, defs, a.a, b, a.unseen_from, a.half_spread, progress)
    OUT.mkdir(parents=True, exist_ok=True)
    stem = f"daycycle_{res.meta['from']}_{res.meta['to']}_{now:%Y%m%d_%H%M}"
    xlsx = dc.write_excel(OUT / f"{stem}.xlsx", res)
    s = dc.summary(res)
    (OUT / f"{stem}.json").write_text(json.dumps(s, default=str, indent=1), encoding="utf-8")
    print(json.dumps({"meta": s["meta"], "verdicts": s["verdicts"]}, default=str, indent=1))
    print("\nAll strategies pooled, unseen period (₹/trade, trades):")
    for r in res.days:
        print(
            f"  Day{r['Day']:>2} {r['Side']} {r['Expiry']:<7}  older {r['Older ₹/trade']} "
            f"({r['Older trades']})  unseen {r['Unseen ₹/trade']} ({r['Unseen trades']})"
        )
    print("\nTop day plans (days chosen on older data, judged unseen):")
    for row in s["plans"]:
        print(
            f"{row['Rank']:>3}. {row['Verdict']:<17} {row['Strategy']}  [{row['Days (side)']}]  "
            f"unseen ₹{row['Unseen ₹/trade']}/trade, {row['Unseen trades']} trades, months + "
            f"{row['Unseen months +']}, weeks + {row['Unseen weeks +']}"
        )
    print(f"\nSpreadsheet: {xlsx}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
