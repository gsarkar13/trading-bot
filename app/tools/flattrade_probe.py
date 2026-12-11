"""Check Flattrade as the market-data broker on the server (D102), with today's login.

    sudo algo-tool flattrade_probe

Calls GetIndexList, TPSeries (today's NIFTY 1-minute candles), GetQuotes (one ATM
option) and listens to the live feed for 20 seconds, then prints a short verdict. The
replies are written to reports/probe/<date>/flattrade_*.json with the session token and
user id removed (checked with the same secret detector the tests use, invariant 18).
Read-only: it places nothing.
"""

from __future__ import annotations

import datetime as dt
import json
import sys
import time
from pathlib import Path
from typing import Any

from app.core.timeutil import IST


def engine_running(iid: str, data: Path = Path("data")) -> bool:
    """Flattrade allows one live data connection per login (D116): a probe opened while
    the engine runs would cut the engine's feed."""
    for f in (data / f"engine-{iid}.pid", data / f"engine-{iid}.lock"):
        try:
            pid = int(f.read_text(encoding="utf-8").strip().splitlines()[0])
        except (OSError, ValueError, IndexError):
            continue
        return Path(f"/proc/{pid}").exists()
    return False


def main() -> int:  # pragma: no cover - needs a live Flattrade login
    from app.adapters.flattrade.auth import VAULT_KEY, FlattradeToken
    from app.adapters.flattrade.data import parse_tpseries
    from app.adapters.fyers.session import open_vault
    from app.adapters.fyers.symbols import SymbolMap, download_master, parse_master
    from app.config.loader import load_config
    from app.config.secrets import Secrets
    from app.core.types import InstrumentKey
    from app.services.data_feed import _flattrade
    from app.tools.fyers_probe import scrub

    cfg = load_config()
    if engine_running(cfg.instance.instance_id):
        print(
            "The engine is running. Flattrade allows one live data connection per login, so "
            "this check would cut the engine's feed. Run it after the engine stops (15:40)."
        )
        return 2
    vault = open_vault(Secrets())
    raw = vault.get(VAULT_KEY)
    if not raw:
        print(
            "No Flattrade login today. Run: sudo algo-tool autologin run --force --only flattrade"
        )
        return 2
    tok = FlattradeToken.from_json(raw)
    hide = [tok.token, tok.client_id]
    now = dt.datetime.now(dt.UTC)
    today = now.astimezone(IST).date()
    out = Path("reports") / "probe" / today.isoformat()
    out.mkdir(parents=True, exist_ok=True)
    smap = SymbolMap(parse_master(download_master("NSE_FO") + download_master("NSE_CM")))
    ok = True

    def save(name: str, obj: Any) -> None:
        (out / f"flattrade_{name}.json").write_text(scrub(obj, hide), encoding="utf-8")

    try:
        feed = _flattrade(cfg, vault, smap, lambda: dt.datetime.now(dt.UTC), None)
    except Exception as e:
        print(f"✗ could not open Flattrade data: {type(e).__name__}: {e}")
        return 1
    c = feed.client
    print(f"✓ session accepted; index tokens {c.fmap.index_tokens}")

    rows = c._post(
        "TPSeries",
        {
            "uid": c.uid,
            "exch": "NSE",
            "token": c.fmap.index_tokens["NIFTY"],
            "st": str(int(dt.datetime.combine(today, dt.time(9, 0), IST).timestamp())),
            "et": str(int(now.timestamp())),
            "intrv": "1",
        },
    )
    save("tpseries_nifty", rows[:5] if isinstance(rows, list) else rows)
    bars = parse_tpseries(rows)
    if bars:
        b = bars[-1]
        print(
            f"✓ history: {len(bars)} NIFTY 1-minute candles today, last "
            f"{b.ts.astimezone(IST):%H:%M} close {b.close} (first raw time: "
            f"{rows[-1].get('time') if isinstance(rows, list) and rows else '-'})"
        )
        # Flattrade also sends a 09:14 pre-open candle (ignored by the engine: the session
        # starts 09:15); what matters is that the 09:15 candle is there
        times = {b.ts.astimezone(IST).time() for b in bars}
        if dt.time(9, 15) in times:
            print("  ✓ 09:15 candle present: candles are stamped by their START minute")
        else:
            print("  ✗ no 09:15 candle: paste this in the chat")
            ok = False
    else:
        print("• history: no candles yet today (normal before 09:16 or on a holiday)")

    spot = None
    q = c._quote("NSE", c.fmap.index_tokens["NIFTY"])
    save("quote_nifty", q)
    try:
        spot = float(q.get("lp") or 0) or None
    except ValueError:
        spot = None
    print(f"{'✓' if spot else '✗'} NIFTY quote: {spot}")
    ok &= spot is not None

    opt = None
    if spot:
        exp = next(e for e in smap.option_expiries("NIFTY") if e >= today)
        k = smap.atm_strike("NIFTY", exp, spot)
        from app.core.types import OptionType

        opt = InstrumentKey.option("NIFTY", exp, k, OptionType.CE)
        oq = c.quotes([smap.symbol(opt)])
        save("quote_option", oq)
        print(f"✓ {opt.canonical}: {oq['d'][0]['v']}")

    ticks: list[Any] = []
    status: list[str] = []
    raw_ft: list[str] = []  # every feed time seen, kept or not (D102 check)
    from app.adapters.flattrade import data as ftdata

    real_parse = ftdata.parse_feed

    def spy(msg: dict[str, Any], *a: Any) -> Any:
        if "ft" in msg and len(raw_ft) < 10:
            raw_ft.append(str(msg["ft"]))
        return real_parse(msg, *a)

    ftdata.parse_feed = spy  # type: ignore[assignment]
    stream = feed.stream_factory(ticks.append, lambda kind, m: status.append(kind))
    stream.start()
    subs = ["NSE:NIFTY50-INDEX", "NSE:INDIAVIX-INDEX"]
    if opt is not None:
        subs.append(smap.symbol(opt))
    stream.subscribe(subs)
    time.sleep(20)
    stream.stop()
    by: dict[str, int] = {}
    for t in ticks:
        by[t.key.canonical] = by.get(t.key.canonical, 0) + 1
    lag = [(t.received_ts - t.exchange_ts).total_seconds() for t in ticks[-50:]]
    save(
        "feed",
        {
            "status": status,
            "ticks_by_key": by,
            "sample": [
                {
                    "key": t.key.canonical,
                    "exchange_ts": t.exchange_ts.isoformat(),
                    "received_ts": t.received_ts.isoformat(),
                    "ltp": str(t.ltp),
                    "bid": str(t.bid),
                    "ask": str(t.ask),
                }
                for t in ticks[:20]
            ],
        },
    )
    connected = "connect" in status
    print(f"{'✓' if connected else '✗'} live feed: connected={connected}, ticks in 20 s: {by}")
    now_s = int(dt.datetime.now(dt.UTC).timestamp())
    print(f"  raw feed times: {raw_ft[:6]} (now {now_s}; a valid one is within seconds of now)")
    if lag:
        print(f"  feed delay (receive - exchange time): median {sorted(lag)[len(lag) // 2]:.1f} s")
    in_market = dt.time(9, 15) <= dt.datetime.now(IST).time() <= dt.time(15, 30)
    if not in_market:
        print("  (outside market hours: snapshots carry no feed time, so 0 ticks is normal)")
    ok &= connected and (bool(ticks) or not in_market)
    print(
        (
            "\nAll good: market data can come from Flattrade."
            if ok
            else "\nSomething failed: paste this output in the chat."
        )
        + f"\nReplies (secrets removed): {out}/flattrade_*.json"
    )
    print(json.dumps({"ok": ok}))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
