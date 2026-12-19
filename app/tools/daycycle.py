"""Weekday study (D152, D153): every strategy on every day, each trade priced on the
CURRENT week's and the NEXT week's contract, call and put trades apart, by weekday.
Laptop (or the server after hours):

    python -m app.tools.day0_import --next-week      (once: next week's real prices)
    python -m app.tools.daycycle --ids all --half-spread 0.28

Writes reports/daycycle/daycycle_<from>_<to>_<stamp>.xlsx and .json: "Summary" (one row
a strategy: current vs next week, calls vs puts, best weekday), "By weekday", "By year",
"Coverage" (where next week's real prices exist) and "Check" (must show 0 differences).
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
    ap.add_argument("--half-spread", type=float, default=None)
    ap.add_argument(
        "--complete-only",
        action="store_true",
        help="only days where index, VIX, current and next week's options are all complete, "
        "and only trades priced on both contracts (D155)",
    )
    ap.add_argument(
        "--require-futures",
        action="store_true",
        help="with --complete-only: also need the futures minutes (exist only from Dec 2025)",
    )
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

    res = dc.run(
        engine, cfg, defs, a.a, b, a.half_spread, progress, a.complete_only, a.require_futures
    )
    OUT.mkdir(parents=True, exist_ok=True)
    tag = "_complete" if a.complete_only else ""
    stem = f"daycycle_{res.meta['from']}_{res.meta['to']}{tag}_{now:%Y%m%d_%H%M}"
    xlsx = dc.write_excel(OUT / f"{stem}.xlsx", res)
    s = dc.summary(res)
    (OUT / f"{stem}.json").write_text(json.dumps(s, default=str, indent=1), encoding="utf-8")
    print(json.dumps(s["meta"], default=str, indent=1))
    print("\nComplete data (unbroken runs of trading days; all of them in the sheet):")
    by: dict[str, list[dict[str, object]]] = {}
    for r in res.data_ranges:
        by.setdefault(str(r["Data"]), []).append(r)
    for name, rs in by.items():
        total = sum(int(str(r["Days"])) for r in rs)
        longest = sorted(rs, key=lambda r: -int(str(r["Days"])))[:3]
        print(
            f"  {name}: {total} days in {len(rs)} runs; longest "
            + ", ".join(f"{r['From']}..{r['To']} ({r['Days']})" for r in longest)
        )
    if res.check.differ:
        print(f"\nWARNING: {res.check.differ} trades priced differently from the Lab:")
        for e in res.check.examples:
            print("  " + e)
    print("\n₹/trade, 1 lot after costs (calls CE / puts PE); best weekday = Tue-expiry period")
    head = f"{'cur CE':>7} {'cur PE':>7} {'next CE':>7} {'next PE':>7}"
    print(f"{'strategy':44} {head}  best (cur | next)")
    for t in res.tables:
        if t.bucket not in ("paper", "chain", "custom") and not t.sid.startswith("str_"):
            continue
        r = dc.summary_row(t)

        def f(x: object) -> str:
            return "-" if x is None else f"{x:.0f}"

        print(
            f"{t.name[:44]:44} {f(r['Cur CE ₹/trade']):>7} {f(r['Cur PE ₹/trade']):>7} "
            f"{f(r['Next CE ₹/trade']):>7} {f(r['Next PE ₹/trade']):>7}  "
            f"{r['Cur best day (tue)']} | {r['Next best day (tue)']}"
        )
    print("(all strategies are in the spreadsheet)")
    print(f"\nSpreadsheet: {xlsx}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
