"""Check the free NIFTY option history against Fyers' own expired-contract candles (D117).

    sudo algo-tool dhan_check            run today's checks (needs today's Fyers login)
    sudo algo-tool dhan_check --status   results so far, no Fyers calls

Fyers' Standard plan allows 10 intraday expired-data requests a day; each check uses one
(a whole contract, all its days, 1-minute candles). The first run also fetches Fyers'
list of NIFTY expiry dates (a different, larger limit) and maps every stored day to its
real expiry. Contracts are picked across all years. Once enough agree (see
`dhan_options.trust_summary`) the Lab starts pricing NIFTY options from the history.
Read-only at Fyers: it places nothing.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path
from typing import Any

from app.core.timeutil import IST
from app.research import dhan_options as dh

UNDERLYING = "NSE:NIFTY50-INDEX"
DAILY_LIMIT = 10  # Fyers Standard: intraday expired-data requests per day


def used_today(db: Any, day: str) -> int:
    r = db.execute("SELECT n FROM requests WHERE day = ?", (day,)).fetchone()
    return int(r[0]) if r else 0


def count_request(db: Any, day: str) -> None:
    db.execute(
        "INSERT INTO requests VALUES (?, 1) ON CONFLICT(day) DO UPDATE SET n = n + 1", (day,)
    )
    db.commit()


def fetch_expiries(db: Any, client: Any, today: dt.date | None = None) -> int:
    """Fyers' NIFTY expiry list (expired contracts only, so never past yesterday): from
    the last expiry already known, or the first stored day, 366 days per request. A
    request Fyers refuses is skipped, never fatal."""
    a, _b = db.execute("SELECT min(day), max(day) FROM days").fetchone()
    if a is None:
        return 0
    known = db.execute("SELECT max(expiry) FROM expiries").fetchone()[0]
    end = (today or dt.datetime.now(IST).date()) - dt.timedelta(days=1)
    start = (
        dt.date.fromisoformat(known) + dt.timedelta(days=1) if known else dt.date.fromisoformat(a)
    )
    got: set[dt.date] = set()
    while start <= end:
        stop = min(end, start + dt.timedelta(days=365))
        try:
            got.update(client.expired_expiries(UNDERLYING, start, stop))
        except Exception as e:
            print(f"Fyers expiry list {start}..{stop} not available ({str(e)[:80]}); skipped.")
        start = stop + dt.timedelta(days=1)
    db.executemany("INSERT OR IGNORE INTO expiries VALUES (?)", [(e.isoformat(),) for e in got])
    db.commit()
    return len(got)


def closes_from(resp: dict[str, Any]) -> dict[int, int]:
    cols = list(resp.get("columns") or ["timestamp", "open", "high", "low", "close", "volume"])
    ti, ci = cols.index("timestamp"), cols.index("close")
    return {int(r[ti]): round(float(r[ci]) * 100) for r in resp.get("candles") or []}


def check_one(
    db: Any, client: Any, expiry: str, strike: int, ot: int, today: str
) -> dict[str, Any]:
    side = "CE" if ot == dh.CE else "PE"
    out: dict[str, Any] = {"expiry": expiry, "strike": strike, "type": side}
    known = {r[0] for r in db.execute("SELECT expiry FROM expiries")}
    if known and expiry not in known:
        out["note"] = "not a Fyers expiry date"
        _save(db, expiry, strike, ot, "", {}, out["note"])
        return out
    days = dh.contract_days(db, expiry)
    if days is None:
        return {**out, "note": "no stored days"}
    symbols = client.expired_contracts(UNDERLYING, dt.date.fromisoformat(expiry))
    sym = dh.fyers_symbol(symbols, strike, ot)
    if sym is None:
        out["note"] = "strike not in Fyers' contract list"
        _save(db, expiry, strike, ot, "", {}, out["note"])
        return out
    count_request(db, today)
    resp = client.expired_candles(sym, days[0], days[1])
    res = dh.compare(dh.our_closes(db, expiry, strike, ot), closes_from(resp))
    from app.research.option_fill import keep_pending

    keep_pending(db, expiry, strike, ot, resp)  # merged into the history once trusted (D119)
    _save(
        db,
        expiry,
        strike,
        ot,
        sym,
        res,
        f"timestamps shifted {res['shift']} s" if res["shift"] else "",
    )
    return {**out, "symbol": sym, **res}


def _save(db: Any, e: str, k: int, ot: int, sym: str, r: dict[str, Any], note: str) -> None:
    db.execute(
        "INSERT OR REPLACE INTO checks(expiry, strike, ot, symbol, checked_at, ours, theirs, "
        "both_, same_close, close_ok, max_diff, vol_ratio, note, bias_rs, bias_pct) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            e,
            k,
            ot,
            sym,
            dt.datetime.now(IST).isoformat(timespec="seconds"),
            r.get("ours", 0),
            r.get("theirs", 0),
            r.get("both", 0),
            r.get("same_close", 0),
            r.get("close_ok", 0),
            r.get("max_diff"),
            None,
            note,
            r.get("bias_rs"),
            r.get("bias_pct"),
        ),
    )
    db.commit()


def line(r: dict[str, Any]) -> str:
    head = f"{r['expiry']} {r['strike']} {r['type']}"
    if r.get("note"):
        return f"  {head}: {r['note']}"
    both = r.get("both", 0)
    if not both:
        return f"  {head}: no common minutes (ours {r.get('ours')}, Fyers {r.get('theirs')})"
    return (
        f"  {head}: {both} minutes, {100 * r['close_ok'] / both:.1f}% agree "
        f"({100 * r['same_close'] / both:.1f}% identical), worst diff Rs {r['max_diff']}"
        + (
            f", bias {r['bias_rs']:+.2f} Rs ({100 * r['bias_pct']:+.2f}%)"
            if r.get("bias_pct") is not None
            else ""
        )
    )


def run_fill(db: Any, cfg: Any) -> dict[str, Any]:  # pragma: no cover - server paths
    """D119: fill the trusted history's missing days/minutes from Fyers' check candles, the
    engine's own option candles and the per-second archive."""
    from app.config.loader import REPO_ROOT
    from app.db.session import make_engine
    from app.research import option_fill as of

    eng = make_engine(cfg.database.url, cfg.database.sqlite_busy_timeout_ms)
    return of.fill(
        db,
        eng,
        Path(cfg.archive.dir),
        dt.datetime.now(IST).date(),
        of.holidays(REPO_ROOT / "config" / "calendar"),
        dh.rule_from_specs(db),
    )


def fill_line(f: dict[str, Any]) -> str:
    if not f.get("trusted"):
        return "Gaps are filled once the history is trusted."
    return (
        f"Filled into the history: {f['fyers_minutes']:,} minutes from Fyers, "
        f"{f['engine_minutes']:,} from the engine's own candles ({len(f['engine_days'])} days), "
        f"{f['archive_minutes']:,} from the per-second archive."
    )


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - needs a Fyers login
    ap = argparse.ArgumentParser(prog="algo-tool dhan_check")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--max", type=int, default=DAILY_LIMIT, help="requests to use today")
    a = ap.parse_args(argv)
    if not dh.DB_PATH.exists():
        print("Import the history first: sudo algo-tool dhan_import")
        return 2
    if a.status:
        from app.tools.dhan_import import status

        return status()
    from app.adapters.base import AuthExpiredError, RateLimitedError
    from app.adapters.fyers.session import load_token, make_client, open_vault
    from app.config.loader import load_config
    from app.config.secrets import Secrets

    cfg = load_config()
    try:
        client = make_client(cfg, load_token(open_vault(Secrets()), dt.datetime.now(dt.UTC)))
    except AuthExpiredError:
        print("No Fyers login today: tap the Fyers login link on Telegram, then run this again.")
        return 2
    db = dh.connect()
    today = dt.datetime.now(IST).date().isoformat()
    last_known = db.execute("SELECT max(expiry) FROM expiries").fetchone()[0]
    week_ago = (dt.date.fromisoformat(today) - dt.timedelta(days=7)).isoformat()
    if last_known is None or last_known < week_ago:  # a newer weekly expiry has passed
        n = fetch_expiries(db, client, dt.date.fromisoformat(today))
        before = dict(db.execute("SELECT day, expiry FROM days").fetchall())
        dh.assign_expiries(db, dh.rule_from_specs(db))
        after = dict(db.execute("SELECT day, expiry FROM days").fetchall())
        moved = sum(1 for d in after if after[d] != before.get(d))
        print(f"Fyers NIFTY expiry list: {n} dates; {moved} stored days moved to another expiry.")
    left = max(0, min(a.max, DAILY_LIMIT - used_today(db, today)))
    if left == 0:
        print(f"Today's {DAILY_LIMIT} Fyers requests are used. Run again tomorrow.")
    results = []
    since = dt.date.fromisoformat(today) - dt.timedelta(days=dh.CHECKABLE_DAYS)
    for e, k, ot in dh.pick_contracts(db, left, seed=int(today.replace("-", "")), since=since):
        try:
            r = check_one(db, client, e, k, ot, today)
        except RateLimitedError as ex:
            print(f"Fyers refused more requests today ({ex}). Run again tomorrow.")
            break
        except Exception as ex:
            r = {
                "expiry": e,
                "strike": k,
                "type": "CE" if ot == dh.CE else "PE",
                "note": f"{type(ex).__name__}: {str(ex)[:120]}",
            }
        results.append(r)
        print(line(r), flush=True)
    dh.fill_bias(db)  # earlier checks, from the Fyers candles already held
    t = dh.trust_summary(db)
    print(
        f"\nSo far: {t['contracts']} contracts over {len(t['years'])} year(s), "
        f"{t['minutes']} minutes compared, {100 * t['match']:.1f}% agree, "
        f"{100 * t['identical']:.1f}% identical."
    )
    if t["bias_pct"] is not None:
        years = ", ".join(f"{y} {100 * b:+.2f}%" for y, b in t["bias_by_year"].items())
        print(
            f"Bias (GitHub minus Fyers, average): Rs {t['bias_rs']:+.2f} = "
            f"{100 * t['bias_pct']:+.2f}% of the price ({years}); "
            + ("no lean either way." if t["unbiased"] else "LEANS ONE WAY: not trusted.")
        )
    print(
        "TRUSTED: the Lab now prices NIFTY options from this history."
        if t["trusted"]
        else f"Not trusted yet: {t['need']} more contract(s) needed (or too many differ, or "
        "a bias). "
        "Run again tomorrow with a Fyers login."
    )
    filled: dict[str, Any] = {}
    if t["trusted"]:
        filled = run_fill(db, cfg)
        print(fill_line(filled))
    out = Path("reports") / "dhan_check"
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{today}.json").write_text(
        json.dumps({"results": results, "summary": t, "filled": filled}, indent=1, default=str),
        "utf-8",
    )
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
