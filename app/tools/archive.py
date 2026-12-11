"""Per-second market archive (D115): checks and housekeeping.

sudo algo-tool archive probe            once, OUTSIDE market hours, engine stopped:
                                        shows a 2nd Flattrade connection is safe
sudo algo-tool archive status           size, days stored, pause / clash state
sudo algo-tool archive export-raw       copy the database's raw ticks to the archive
sudo algo-tool archive finalize --date 2026-12-11   join a day left unfinished
sudo algo-tool archive show --date 2026-12-11 [--key INDEX|NIFTY]
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
import time
from pathlib import Path
from typing import Any

from app.core.timeutil import IST


def _root() -> Path:
    from app.config.loader import load_config

    return Path(load_config().archive.dir)


def probe() -> int:  # pragma: no cover - needs a live Flattrade login
    """Open connection A, then B, and check A keeps working while B is up."""
    from app.adapters.flattrade.auth import VAULT_KEY, FlattradeToken
    from app.adapters.flattrade.data import FeedMap, FlattradeTickStream, QuoteCache
    from app.adapters.flattrade.symbols import MASTER_URLS, FlattradeSymbols, parse_nfo_master
    from app.adapters.fyers.session import open_vault
    from app.adapters.fyers.symbols import SymbolMap
    from app.config.secrets import Secrets
    from app.core.types import InstrumentKey
    from app.services.archive import PROBE_FILE
    from app.services.execution_setup import _download

    now = dt.datetime.now(IST)
    if now.weekday() < 5 and dt.time(8, 45) <= now.time() <= dt.time(15, 40):
        print("Run this outside market hours (after 15:45 or before 08:45), engine stopped.")
        return 2
    raw = open_vault(Secrets()).get(VAULT_KEY)
    if not raw:
        print("No Flattrade login. Run: sudo algo-tool autologin run --force --only flattrade")
        return 2
    tok = FlattradeToken.from_json(raw).require_valid(dt.datetime.now(dt.UTC))
    ft = FlattradeSymbols(parse_nfo_master(_download(MASTER_URLS["NFO_INDEX"])))
    fmap = FeedMap(SymbolMap([]), ft)
    events: dict[str, list[tuple[float, str]]] = {"A": [], "B": []}
    caches = {"A": QuoteCache(), "B": QuoteCache()}

    def stream(name: str) -> FlattradeTickStream:
        return FlattradeTickStream(
            tok.client_id,
            tok.token,
            fmap,
            caches[name],
            lambda _t: None,
            lambda kind, _m: events[name].append((time.monotonic(), kind)),
        )

    def wait(cond: Any, s: float) -> bool:
        end = time.monotonic() + s
        while time.monotonic() < end:
            if cond():
                return True
            time.sleep(0.2)
        return False

    a, b = stream("A"), stream("B")
    a.subscribe_keys([InstrumentKey.index("NIFTY")])
    a.start()
    ok = True
    if not wait(lambda: a.connected, 20):
        print("✗ connection A did not log in")
        a.stop()
        return 1
    print("✓ connection A logged in")
    b.subscribe_keys([InstrumentKey.index("BANKNIFTY")])
    b_at = time.monotonic()
    b.start()
    if not wait(lambda: b.connected, 20):
        print("✗ connection B did not log in (a second connection is refused)")
        ok = False
    else:
        print("✓ connection B logged in")
    time.sleep(20)
    a_closed = [k for t, k in events["A"] if t >= b_at and k in ("close", "error")]
    if a_closed or not a.connected:
        print(f"✗ connection A was dropped after B connected ({', '.join(a_closed) or 'down'})")
        ok = False
    else:
        print("✓ connection A stayed up for 20 s with B connected")
    a.subscribe_keys([InstrumentKey.index("INDIAVIX")])
    if wait(lambda: caches["A"].get("NSE", fmap.index_tokens["INDIAVIX"]) is not None, 15):
        print("✓ connection A still answers new subscriptions")
    else:
        print("✗ connection A stopped answering")
        ok = False
    a.stop()
    b.stop()
    root = _root()
    root.mkdir(parents=True, exist_ok=True)
    if ok:
        (root / PROBE_FILE).write_text(
            json.dumps({"at": dt.datetime.now(IST).isoformat(timespec="seconds")}), "utf-8"
        )
        print("\nAll good: the archive can run beside the engine. It starts at 09:00 tomorrow.")
        return 0
    (root / PROBE_FILE).unlink(missing_ok=True)
    print("\nNot safe: the archive stays off. Paste this output in the chat.")
    return 1


def status() -> int:
    from app.research.tickarchive import archive_bytes, stored_days
    from app.services.archive import PAUSE_FILE, PROBE_FILE

    root = _root()
    days = stored_days(root)
    sec = [d for d, k, _p in days if k == "sec"]
    raw = [d for d, k, _p in days if k == "raw"]
    print(f"Archive {root}: {archive_bytes(root) / 1e6:.1f} MB")
    print(f"  per-second days: {len(sec)}" + (f" ({sec[0]} .. {sec[-1]})" if sec else ""))
    print(f"  raw-tick days:   {len(raw)}" + (f" ({raw[0]} .. {raw[-1]})" if raw else ""))
    print(
        f"  probe passed:    {'yes' if (root / PROBE_FILE).exists() else 'NO (run: archive probe)'}"
    )
    pause = root / PAUSE_FILE
    print(f"  paused:          {pause.read_text('utf-8').strip() if pause.exists() else 'no'}")
    for c in sorted(root.glob("conflict_*.json")):
        print(f"  stopped by clash: {c.stem.removeprefix('conflict_')} {c.read_text('utf-8')}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="algo-tool archive")
    ap.add_argument("cmd", choices=["probe", "status", "export-raw", "finalize", "show"])
    ap.add_argument("--date", type=dt.date.fromisoformat)
    ap.add_argument("--key")
    a = ap.parse_args(argv)
    if a.cmd == "probe":
        return probe()
    if a.cmd == "status":
        return status()
    root = _root()
    if a.cmd == "finalize":
        from app.services.archive import finalize_day

        info = finalize_day(root, a.date or dt.datetime.now(IST).date())
        print(json.dumps(info, default=str))
        return 0
    if a.cmd == "export-raw":
        from app.config.loader import load_config
        from app.db.session import make_engine
        from app.services.archive import export_missing_raw, export_raw_ticks

        cfg = load_config()
        db = make_engine(cfg.database.url, cfg.database.sqlite_busy_timeout_ms)
        done = (
            [export_raw_ticks(db, root, a.date)]
            if a.date
            else export_missing_raw(db, root, dt.datetime.now(IST).date())
        )
        for r in done:
            print(f"{r['day']}: {r.get('rows', 0)} ticks, {r.get('bytes', 0) / 1e6:.1f} MB")
        print(f"{len(done)} day(s) exported")
        return 0
    if a.cmd == "show":
        from app.research.tickarchive import read_day

        if a.date is None:
            print("--date is needed")
            return 2
        data = read_day(root, a.date, "sec", {a.key} if a.key else None)
        for k, rows in sorted(data.items()):
            print(f"{k}: {len(rows)} seconds")
            if a.key:
                for r in rows[:20]:
                    print("  ", r)
        return 0
    return 2


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
