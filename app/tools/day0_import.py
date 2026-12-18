"""Import real next-week option candles for expiry days (Day0, D134) into data/options_day0.db.

    python -m app.tools.day0_import            (on the laptop; ~1.5 GB is downloaded once)
    python -m app.tools.day0_import --status
    python -m app.tools.day0_import --next-week   (D152: next week's contract on EVERY day,
                                                   into data/options_next.db, for daycycle)

Reads two public data sets pinned to a commit and a SHA-256 per file (Dhan's data via
Hugging Face for Dec 2020 - Dec 2025, an Upstox export for Oct 2024 - Sep 2026), keeps only
next week's contract on expiry days, and stores a day only after it matched the trusted
5-year history on the following trading day. Needs the trusted history
(data/options_dhan.db, synced to the laptop every night). Downloads are deleted after
use unless --keep. The nightly sync never touches the file it writes.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path

from app.core.timeutil import IST


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="day0_import", description=__doc__)
    ap.add_argument("--status", action="store_true", help="show what is stored, download nothing")
    ap.add_argument("--keep", action="store_true", help="keep the downloaded files")
    ap.add_argument("--on-server", action="store_true", help="allow it on the trading server")
    ap.add_argument(
        "--next-week",
        action="store_true",
        help="next week's contract on every trading day (D152) into data/options_next.db",
    )
    a = ap.parse_args(argv)
    from app.config.loader import load_config
    from app.research import day0_options as d0
    from app.research import dhan_options as dh
    from app.tools.mine import refused

    if a.status:
        days = d0.stored_days(d0.NEXT_PATH if a.next_week else None)
        print(json.dumps({"stored": len(days), "days": days}, indent=1))
        return 0
    cfg = load_config()
    why = refused(cfg.instance.instance_role.value, a.on_server, dt.datetime.now(IST))
    if why:
        print(why)
        return 2
    if not dh.trusted():
        print(
            "The 5-year option history is not trusted yet (algo-tool dhan_check): "
            "nothing to check against."
        )
        return 2
    out = d0.run(dh.DB_PATH, keep=a.keep, every_day=a.next_week)
    rep = Path("reports") / "day0"
    rep.mkdir(parents=True, exist_ok=True)
    tag = "next_" if a.next_week else ""
    f = rep / f"import_{tag}{dt.datetime.now(IST):%Y%m%d_%H%M}.json"
    f.write_text(json.dumps(out, indent=1))
    if a.next_week:
        print(
            f"\nStored next week's candles for {out['stored']} of {out['expiry_days']} trading "
            f"days ({out['stored_by_source']}), {out['first']} .. {out['last']}; "
            f"{out['without_data']} days have none (Day1-Day5 not tested there)."
        )
        return 0
    print(
        f"\nStored next-week candles for {out['stored']} of {out['expiry_days']} expiry days "
        f"({out['stored_by_source']}), {out['first']} .. {out['last']}; "
        f"{out['without_data']} expiry days have none and are not traded by the studies."
    )
    if out["rejected"]:
        print(f"Refused (did not match the trusted history): {len(out['rejected'])}, see {f}")
    print(f"Report: {f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
