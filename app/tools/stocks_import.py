"""Import 1-minute history of the 50 NIFTY stocks (D138) into data/stocks_1m.db.

    python -m app.tools.stocks_import          (on the laptop; ~2.6 GB downloaded once)
    python -m app.tools.stocks_import --status

Public data set (MIT), pinned to a commit and each file's SHA-256. Its NIFTY 50 minutes
are first checked against the trusted NIFTY minutes on this laptop; if they disagree,
nothing is stored. Minutes from Nov 2021 to 8 Apr 2026. Downloads are deleted after use
unless --keep; the nightly sync never touches the file it writes.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sqlite3
import sys
from pathlib import Path

from app.core.timeutil import IST


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="stocks_import", description=__doc__)
    ap.add_argument("--status", action="store_true", help="show what is stored")
    ap.add_argument("--keep", action="store_true", help="keep the downloaded files")
    ap.add_argument("--on-server", action="store_true", help="allow it on the trading server")
    a = ap.parse_args(argv)
    from app.config.loader import load_config
    from app.research import stocks as st
    from app.tools.mine import refused

    if a.status:
        if not st.DB_PATH.exists():
            print("Nothing stored yet.")
            return 0
        con = sqlite3.connect(f"file:{st.DB_PATH}?mode=ro", uri=True)
        rows = con.execute("SELECT sym, rows FROM files ORDER BY sym").fetchall()
        chk = con.execute("SELECT value FROM checks WHERE name = 'nifty'").fetchone()
        print(json.dumps({"symbols": dict(rows), "nifty_check": chk[0] if chk else None}, indent=1))
        return 0
    cfg = load_config()
    why = refused(cfg.instance.instance_role.value, a.on_server, dt.datetime.now(IST))
    if why:
        print(why)
        return 2
    from app.db.session import make_engine
    from app.research.miner import data as md

    eng = make_engine(cfg.database.url, cfg.database.sqlite_busy_timeout_ms)
    print("Reading the trusted NIFTY minutes ...", flush=True)
    ours = md.load(eng, st.FROM, dt.datetime.now(IST).date())
    trusted = {int(t.timestamp()): c for t, c in zip(ours.m.ts, ours.m.c, strict=True)}
    try:
        out = st.run(trusted, keep=a.keep)
    except ValueError as e:
        print(f"Refused: {e}")
        return 2
    rep = Path("reports") / "stocks"
    rep.mkdir(parents=True, exist_ok=True)
    f = rep / f"import_{dt.datetime.now(IST):%Y%m%d_%H%M}.json"
    f.write_text(json.dumps(out, indent=1))
    print(
        f"\nStored {out['symbols']} stocks, {out['first']} .. {out['last']}. "
        f"NIFTY check: {out['nifty_check']}. Report: {f}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
