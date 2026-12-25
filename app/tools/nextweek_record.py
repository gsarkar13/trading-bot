"""Record next week's NIFTY option candles from Flattrade (D154): `sudo algo-tool nextweek_record`.

Runs by itself after the close on weekdays (algo-nextweek.timer, 16:05 IST); run it by
hand to fill the last two weeks now, or to see what is stored:

    sudo algo-tool nextweek_record            (today and earlier days still possible)
    sudo algo-tool nextweek_record --status

Needs the day's Flattrade login (07:00, automatic). Writes data/options_next_live.db and,
when the laptop sync is set up, a consistent copy the laptop pulls at night.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import sys
from pathlib import Path
from typing import Any

from app.core.timeutil import IST, ist_dt

log = logging.getLogger("nextweek")


def trading_days(today: dt.date, holidays: set[str], back: int = 40) -> list[dt.date]:
    out = []
    for i in range(back, -1, -1):
        d = today - dt.timedelta(days=i)
        if d.weekday() < 5 and d.isoformat() not in holidays:
            out.append(d)
    return out


def status(path: Path) -> int:
    from app.research import day0_options as d0

    days = d0.stored_days(path)
    print(json.dumps({"stored": len(days), "days": days}, indent=1))
    return 0


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - needs a Flattrade login
    from app.adapters.base import InstrumentMappingError
    from app.adapters.flattrade.data import parse_tpseries
    from app.adapters.fyers.session import open_vault
    from app.adapters.fyers.symbols import SymbolMap, download_master, parse_master
    from app.config.loader import REPO_ROOT, load_config
    from app.config.secrets import Secrets
    from app.core.types import InstrumentKey, OptionType
    from app.research import dhan_options as dh
    from app.research import next_week_live as nw
    from app.research import option_fill as of
    from app.research import sync as sy
    from app.services.data_feed import _flattrade

    ap = argparse.ArgumentParser(prog="algo-tool nextweek_record", description=__doc__)
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--days", type=int, default=nw.LOOKBACK, help="trading days back to try")
    ap.add_argument("--force", action="store_true", help="run even on an NSE holiday")
    a = ap.parse_args(argv)
    from app.core.logsetup import setup_logging

    setup_logging(None)  # redacted; the Flattrade token is in the request bodies
    if a.status:
        return status(nw.LIVE_PATH)
    now = dt.datetime.now(IST)
    hol = of.holidays(REPO_ROOT / "config" / "calendar")
    if not a.force and now.date().isoformat() in hol:
        print(f"NSE holiday ({now.date().isoformat()}): skipping next-week recording.")
        return 0
    if now.weekday() < 5 and dt.time(9, 0) <= now.time() < dt.time(15, 35):
        print("Market hours: run it after the close (it would compete with the engine).")
        return 2
    cfg = load_config()
    vault = open_vault(Secrets())
    smap = SymbolMap(parse_master(download_master("NSE_FO") + download_master("NSE_CM")))
    feed = _flattrade(cfg, vault, smap, lambda: dt.datetime.now(dt.UTC), None)
    c = feed.client
    ft_exp = {
        i.key.expiry
        for i in c.fmap.ft.infos()
        if i.key.kind == "OPT" and i.key.underlying == "NIFTY" and i.key.expiry
    }
    hist = dh.open_store() if dh.DB_PATH.exists() else None
    expiries = sorted(ft_exp | set(hist.expiries() if hist is not None else []))

    def candles(kind: str, exp: dt.date, k: int | None, ot: str | None, day: dt.date) -> Any:
        try:
            if kind == "INDEX":
                exch, tok = c.fmap.scrip(InstrumentKey.index("NIFTY"))
            else:
                key = InstrumentKey.option("NIFTY", exp, int(k or 0), OptionType(ot or "CE"))
                exch, tok = c.fmap.scrip(key)
        except InstrumentMappingError:
            return []  # strike not listed
        rows = c._post(
            "TPSeries",
            {
                "uid": c.uid,
                "exch": exch,
                "token": tok,
                "st": str(int(ist_dt(day, dt.time(9, 0)).timestamp())),
                "et": str(int(ist_dt(day, dt.time(15, 45)).timestamp())),
                "intrv": "1",
            },
        )
        return parse_tpseries(rows)

    db = nw.connect()
    res = nw.run(
        db,
        now.date(),
        trading_days(now.date(), hol),
        expiries,
        candles,
        current=hist,
        lookback=a.days,
        log=log.info,
    )
    db.close()
    print(res.line())
    if sy.TOKEN_FILE.exists() and nw.LIVE_PATH.exists():  # the laptop pulls a copy (D121)
        sy.snapshot_options(nw.LIVE_PATH, sy.NEXT_LIVE_SNAPSHOT)
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
