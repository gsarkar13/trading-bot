"""How much free 1-minute history does Upstox give, and does it agree with ours? (D136)

    python -m app.tools.upstox_probe          (on the laptop)

Needs an Upstox **Analytics token**: Upstox developer portal -> Apps -> Analytics tab ->
generate (free, read-only, valid 1 year). The probe asks for it with a hidden prompt and
can save it to this laptop's .env (ALGO_UPSTOX_TOKEN); it is never printed, logged or sent
anywhere but api.upstox.com. Asks for 1-minute candles of NIFTY, India VIX and two NIFTY
heavyweights in January 2022, January 2024 and last month, and compares NIFTY's closes
with the trusted minutes already stored here. Writes reports/upstox/probe_<stamp>.json.
"""

from __future__ import annotations

import datetime as dt
import getpass
import json
import os
import sys
import urllib.parse
from pathlib import Path
from typing import Any

from app.core.timeutil import IST

API = "https://api.upstox.com/v3/historical-candle"
ENV = Path(".env")
KEY = "ALGO_UPSTOX_TOKEN"
INSTRUMENTS = {
    "NIFTY": "NSE_INDEX|Nifty 50",
    "INDIAVIX": "NSE_INDEX|India VIX",
    "HDFCBANK": "NSE_EQ|INE040A01034",
    "RELIANCE": "NSE_EQ|INE002A01018",
}


def token(ask: Any = getpass.getpass, read: Any = input) -> str:
    if os.environ.get(KEY):
        return os.environ[KEY]
    if ENV.exists():
        for line in ENV.read_text().splitlines():
            if line.startswith(f"{KEY}="):
                return line.split("=", 1)[1].strip()
    tok = str(ask("Upstox analytics token (typing is hidden): ")).strip()
    if tok and str(read("Save it in this laptop's .env for next time? [y/N] ")).lower() == "y":
        with ENV.open("a") as f:
            f.write(f"\n{KEY}={tok}\n")
    return tok


def url(instrument: str, a: dt.date, b: dt.date) -> str:
    key = urllib.parse.quote(instrument, safe="")
    return f"{API}/{key}/minutes/1/{b.isoformat()}/{a.isoformat()}"


def candles(client: Any, tok: str, instrument: str, a: dt.date, b: dt.date) -> dict[str, Any]:
    r = client.get(
        url(instrument, a, b),
        headers={"Authorization": f"Bearer {tok}", "Accept": "application/json"},
    )
    if r.status_code != 200:
        try:
            msg = r.json().get("errors", [{}])[0].get("message", "")
        except Exception:
            msg = ""
        return {"ok": False, "status": r.status_code, "error": str(msg)[:200]}
    rows = r.json().get("data", {}).get("candles", [])
    stamps = sorted(int(dt.datetime.fromisoformat(c[0]).timestamp()) for c in rows)
    return {
        "ok": True,
        "candles": len(rows),
        "days": len({dt.datetime.fromtimestamp(t, IST).date() for t in stamps}),
        "first": dt.datetime.fromtimestamp(stamps[0], IST).isoformat() if stamps else None,
        "last": dt.datetime.fromtimestamp(stamps[-1], IST).isoformat() if stamps else None,
        "closes": {int(dt.datetime.fromisoformat(c[0]).timestamp()): float(c[4]) for c in rows},
        "volume": sum(int(c[5] or 0) for c in rows),
    }


def agreement(theirs: dict[int, float], ours: dict[int, float]) -> dict[str, Any]:
    both = [t for t in theirs if t in ours]
    if not both:
        return {"minutes_compared": 0}
    same = sum(abs(theirs[t] - ours[t]) <= 0.05 for t in both)
    near = sum(abs(theirs[t] - ours[t]) <= max(0.5, 0.0002 * ours[t]) for t in both)
    return {
        "minutes_compared": len(both),
        "identical": round(same / len(both), 4),
        "within_0.02pct": round(near / len(both), 4),
    }


def windows(today: dt.date) -> list[tuple[str, dt.date, dt.date]]:
    first = today.replace(day=1)
    prev_end = first - dt.timedelta(days=1)
    return [
        ("Jan 2022", dt.date(2022, 1, 3), dt.date(2022, 1, 31)),
        ("Jan 2024", dt.date(2024, 1, 1), dt.date(2024, 1, 31)),
        ("last month", prev_end.replace(day=1), prev_end),
    ]


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - network
    import httpx2 as httpx

    from app.config.loader import load_config
    from app.db.session import make_engine
    from app.research.miner import data as md

    cfg = load_config()
    eng = make_engine(cfg.database.url, cfg.database.sqlite_busy_timeout_ms)
    tok = token()
    if not tok:
        print("No token: nothing to do.")
        return 2
    out: dict[str, Any] = {}
    with httpx.Client(timeout=60.0) as client:
        for label, a, b in windows(dt.datetime.now(IST).date()):
            ours_data = md.load(eng, a, b)
            ours = {
                int(t.timestamp()): c for t, c in zip(ours_data.m.ts, ours_data.m.c, strict=True)
            }
            for name, inst in INSTRUMENTS.items():
                got = candles(client, tok, inst, a, b)
                closes = got.pop("closes", {})
                if name == "NIFTY" and got.get("ok"):
                    got["vs_trusted"] = agreement(closes, ours)
                out[f"{label} | {name}"] = got
                print(f"{label:10} {name:9} {json.dumps(got)}", flush=True)
    rep = Path("reports") / "upstox"
    rep.mkdir(parents=True, exist_ok=True)
    f = rep / f"probe_{dt.datetime.now(IST):%Y%m%d_%H%M}.json"
    f.write_text(json.dumps(out, indent=1))
    print(f"\nReport: {f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
