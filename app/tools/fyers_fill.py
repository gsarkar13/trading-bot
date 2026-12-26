"""Fill data gaps from Fyers' expired-contract candles, 10 requests a day (D169).

    sudo algo-tool fyers_fill           spend today's requests (needs today's Fyers login)
    sudo algo-tool fyers_fill --auto    same, for the daily timer (exits 0 if no login/work)
    sudo algo-tool fyers_fill --plan    what is still missing and how many days it takes

Order: NIFTY futures 1-minute candles first (one request per monthly contract, the volume
for RVOL/VWAP strategies before 2025-12-18), then the option history's missing days
(strikes around the money, nearest first). Run it once a day until the plan is empty.
Shares the daily limit with `dhan_check`. Read-only at Fyers: it places nothing.
"""

from __future__ import annotations

import argparse
import datetime as dt
import gc
import math
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from app.core.timeutil import IST, in_session, to_ist
from app.research import dhan_options as dh
from app.research import fyers_fill as ff
from app.research import option_fill as of
from app.tools.dhan_check import DAILY_LIMIT, UNDERLYING, count_request, fetch_expiries, used_today

FUT_KEY = "FUTC|NIFTY"


def make_plan(db: Any, engine: Any, cfg: Any, today: dt.date, width: int) -> dict[str, Any]:
    from app.config.loader import REPO_ROOT
    from app.data.store import load_bars
    from app.research.dataset import SOURCES

    done = ff.tried(db)
    traded = of.traded_days(engine)
    since = today - dt.timedelta(days=ff.FYERS_DAYS)
    from app.engine.history import _s1

    roll = _s1(cfg).futures_roll_days_before_expiry  # the recorder's roll (section 7.3)
    monthly = ff.monthly_expiries(r[0] for r in db.execute("SELECT expiry FROM expiries"))
    futs = []
    for exp, days in ff.future_windows(monthly, since, today - dt.timedelta(days=1), roll):
        sym = ff.future_symbol("NIFTY", exp)
        if exp >= today or sym in done:
            continue
        have = {
            to_ist(b.ts).date()
            for b in load_bars(engine, FUT_KEY, "1m", SOURCES, days[0], days[-1])
        }
        need = [d for d in days if d.isoformat() in traded and d not in have]
        if need:
            futs.append((sym, need))
    hols = of.holidays(REPO_ROOT / "config" / "calendar")
    rule = dh.rule_from_specs(db)
    g = of.gaps(db, today, hols, traded)
    fill_days = {r[0] for r in db.execute("SELECT day FROM days WHERE expiry_src = 'fill'")}
    missing: dict[str, tuple[str, int]] = {}
    needed_contracts: set[tuple[str, int, int]] = set()
    for day in sorted(set(g["missing_days"]) | fill_days):
        d = dt.date.fromisoformat(day)
        if d < since:
            continue
        oexp = of._expiry_for(db, day, rule)
        if oexp is None or oexp >= today.isoformat():
            continue  # Fyers serves expired contracts only
        closes = [
            b.close
            for b in load_bars(engine, "INDEX|NIFTY", "1m", SOURCES, d, d)
            if to_ist(b.ts).date() == d and in_session(b.ts)
        ]
        k0 = ff.atm(closes)
        if k0 is None:
            continue
        have_c: set[tuple[int, int]] = set()
        if day in fill_days:
            a = dh.ist_epoch(d, dt.time(0, 0))
            have_c = {
                (int(r[0]), int(r[1]))
                for r in db.execute(
                    "SELECT DISTINCT strike, ot FROM bars WHERE ts BETWEEN ? AND ?",
                    (a, a + 86399),
                )
            }
        missing_c = [
            (oexp, k0 + off * ff.STEP, ot)
            for off in range(-width, width + 1)
            for ot in (0, 1)
            if (k0 + off * ff.STEP, ot) not in have_c
            and f"OPT {oexp} {k0 + off * ff.STEP} {'CE' if ot == dh.CE else 'PE'}" not in done
        ]
        if missing_c:
            missing[day] = (oexp, k0)
            needed_contracts.update(missing_c)
    opts = [c for c in ff.option_plan(missing, width) if (c[0], c[1], c[2]) in needed_contracts]
    return {"futures": futs, "options": opts, "option_days": sorted(missing)}


def summary(p: dict[str, Any]) -> str:
    n = len(p["futures"]) + len(p["options"])
    days = math.ceil(n / DAILY_LIMIT)
    od = p["option_days"]
    return (
        f"Still to fetch: {len(p['futures'])} futures contracts, {len(p['options'])} option "
        f"contracts for {len(od)} missing day(s)"
        + (f" ({od[0]} .. {od[-1]})" if od else "")
        + (f"; about {days} more day(s) of runs." if n else "; nothing left.")
    )


def _sqlite_db_path(url: str) -> Path | None:
    """File path for a sqlite:/// URL, or None for non-file/missing databases."""
    if url.startswith("sqlite:///"):
        p = Path(url.removeprefix("sqlite:///"))
        return p if p.exists() else None
    return None


def engine_running() -> bool:
    """True when systemd reports algo-engine.service is active (Linux server)."""
    systemctl = shutil.which("systemctl")
    if systemctl is None:
        return False
    try:
        return (
            subprocess.run(  # noqa: S603 - fixed systemctl query, no user input
                [systemctl, "is-active", "--quiet", "algo-engine.service"],
                check=False,
                timeout=5,
            ).returncode
            == 0
        )
    except (OSError, subprocess.SubprocessError):
        return False


def refresh_sync_snapshots(
    cfg: Any,
    today: dt.date,
    *,
    fut_added: int = 0,
    opt_added: int = 0,
    options_db: Path | None = None,
    snapshot_path: Path | None = None,
    token_file: Path | None = None,
    backup_dir: Path = Path("data") / "backups",
    is_engine_running: Callable[[], bool] = engine_running,
) -> dict[str, bool]:
    """Refresh read-only laptop sync copies after filling (D178).

    * options_dhan.db -> data/sync/options_dhan.db whenever option rows were added,
      no snapshot exists yet, or the live file is newer than the snapshot.
    * platform.db -> data/backups/platform-YYYYMMDD.db when futures bars were added
      and algo-engine is not running (avoids RAM/IO pressure during live trading).
    """
    from app.research import dhan_options as dh
    from app.research import sync as sy
    from app.services.recorder import backup_sqlite

    tok = sy.TOKEN_FILE if token_file is None else token_file
    if not tok.exists():
        return {"options": False, "platform": False}
    odb = dh.DB_PATH if options_db is None else options_db
    snap = sy.SNAPSHOT if snapshot_path is None else snapshot_path
    refreshed = {"options": False, "platform": False}
    if odb.exists() and (
        opt_added > 0 or not snap.exists() or odb.stat().st_mtime > snap.stat().st_mtime
    ):
        sy.snapshot_options(odb, snap)
        refreshed["options"] = True
        gc.collect()
    if fut_added > 0:
        db_path = _sqlite_db_path(cfg.database.url)
        if db_path is not None:
            if is_engine_running():
                print(
                    "Skipped platform.db sync snapshot while algo-engine is running; "
                    "it will refresh after close."
                )
            else:
                backup_sqlite(db_path, backup_dir, today)
                refreshed["platform"] = True
                gc.collect()
    return refreshed


def _filled_minutes(res: dict[str, Any]) -> int:
    if not res.get("trusted"):
        return 0
    return int(
        res.get("fyers_minutes", 0) + res.get("engine_minutes", 0) + res.get("archive_minutes", 0)
    )


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - needs a Fyers login
    ap = argparse.ArgumentParser(prog="algo-tool fyers_fill")
    ap.add_argument("--plan", action="store_true", help="show what is missing; no Fyers calls")
    ap.add_argument(
        "--auto",
        action="store_true",
        help="timer mode: exit 0 cleanly when no Fyers login, DB, or pending work exists",
    )
    ap.add_argument("--max", type=int, default=DAILY_LIMIT, help="requests to use today")
    ap.add_argument("--width", type=int, default=3, help="strikes each side of the money")
    a = ap.parse_args(argv)
    if not dh.DB_PATH.exists():
        print("Import the option history first: sudo algo-tool dhan_import")
        return 0 if a.auto else 2
    from app.config.loader import load_config
    from app.data.store import upsert_bars
    from app.db.session import make_engine

    cfg = load_config()
    engine = make_engine(cfg.database.url, cfg.database.sqlite_busy_timeout_ms)
    db = dh.connect()
    ff.migrate(db)
    of.migrate(db)
    today = dt.datetime.now(IST).date()
    arc = Path(cfg.archive.dir)
    from app.config.loader import REPO_ROOT

    hols = of.holidays(REPO_ROOT / "config" / "calendar")
    if a.plan:
        print(summary(make_plan(db, engine, cfg, today, a.width)))
        db.close()
        return 0

    from app.adapters.base import AuthExpiredError, RateLimitedError
    from app.adapters.fyers.session import load_token, make_client, open_vault
    from app.config.secrets import Secrets

    try:
        client = make_client(cfg, load_token(open_vault(Secrets()), dt.datetime.now(dt.UTC)))
    except AuthExpiredError:
        msg = "No Fyers login today: tap the Fyers login link on Telegram, then run this again."
        print(f"{msg} (auto-skipping)" if a.auto else msg)
        db.close()
        return 0 if a.auto else 2
    last = db.execute("SELECT max(expiry) FROM expiries").fetchone()[0]
    if last is None or last < (today - dt.timedelta(days=7)).isoformat():
        print(f"Fyers NIFTY expiry list: {fetch_expiries(db, client, today)} dates.")
    opt_added = _filled_minutes(
        of.fill(db, engine, arc, today, hols, dh.rule_from_specs(db))
    )  # engine/archive first
    fut_added = 0
    opt_pending = 0
    p = make_plan(db, engine, cfg, today, a.width)
    print(summary(p))
    if not p["futures"] and not p["options"]:
        db.close()
        snaps = refresh_sync_snapshots(cfg, today, fut_added=0, opt_added=opt_added)
        if any(snaps.values()):
            print(f"Sync snapshots refreshed: {snaps}")
        return 0
    day = today.isoformat()
    left = max(0, min(a.max, DAILY_LIMIT - used_today(db, day)))
    if left == 0:
        print(f"Today's {DAILY_LIMIT} Fyers requests are used. Run again tomorrow.")
    lists: dict[str, list[str] | None] = {}
    if p["options"] and not dh.trust_summary(db)["trusted"]:
        print("Option history not trusted yet (run dhan_check first): option days skipped.")
        p["options"] = []
    try:
        for sym, need in p["futures"]:
            if left == 0:
                break
            count_request(db, day)
            left -= 1
            try:
                resp = client.expired_candles(sym, need[0], need[-1])
                bars = [b for b in ff.bars_from(resp, set(need)) if in_session(b.ts)]
                n = upsert_bars(engine, FUT_KEY, "1m", "fyers_hist", bars)
                fut_added += n
                ff.mark(db, sym, "FUT", day, n, "" if n else "no candles")
                print(
                    f"  {sym}: {n:,} minutes over {len({to_ist(b.ts).date() for b in bars})} day(s)"
                )
            except (RateLimitedError, AuthExpiredError):
                raise
            except Exception as e:
                if ff.permanent(e):  # transient errors are retried on a later run
                    ff.mark(db, sym, "FUT", day, 0, f"{type(e).__name__}: {str(e)[:100]}")
                print(f"  {sym}: not fetched ({str(e)[:100]})")
        for exp, k, ot, d0, d1 in p["options"]:
            if left == 0:
                break
            side = "CE" if ot == dh.CE else "PE"
            key = f"OPT {exp} {k} {side}"
            if exp not in lists:
                try:
                    lists[exp] = client.expired_contracts(UNDERLYING, dt.date.fromisoformat(exp))
                except (RateLimitedError, AuthExpiredError):
                    raise
                except Exception as e:
                    print(f"  contract list {exp}: not available ({str(e)[:100]})")
                    lists[exp] = [] if ff.permanent(e) else None
            if lists[exp] is None:
                continue  # list not available today: tried again on a later run
            sym = dh.fyers_symbol(lists[exp] or [], k, ot)
            if sym is None:
                ff.mark(db, key, "OPT", day, 0, "not in Fyers' contract list")
                continue
            count_request(db, day)
            left -= 1
            try:
                resp = client.expired_candles(sym, d0, d1)
                n = of.keep_pending(db, exp, k, ot, resp)
                opt_pending += n
                ff.mark(db, key, "OPT", day, n, "" if n else "no candles")
                print(f"  {exp} {k} {side}: {n:,} minutes")
            except (RateLimitedError, AuthExpiredError):
                raise
            except Exception as e:
                if ff.permanent(e):
                    ff.mark(db, key, "OPT", day, 0, f"{type(e).__name__}: {str(e)[:100]}")
                print(f"  {exp} {k} {side}: not fetched ({str(e)[:100]})")
    except RateLimitedError as e:
        print(f"Fyers refused more requests today ({e}). Run again tomorrow.")
    except AuthExpiredError:
        print("The Fyers login ended during the run: log in again (Telegram) and re-run.")
    f = of.fill(db, engine, arc, today, hols, dh.rule_from_specs(db))
    if f.get("trusted"):
        print(f"Option history: {f['fyers_minutes']:,} minutes added from Fyers.")
    opt_added += opt_pending + _filled_minutes(f)
    print(summary(make_plan(db, engine, cfg, today, a.width)))
    db.close()
    snaps = refresh_sync_snapshots(cfg, today, fut_added=fut_added, opt_added=opt_added)
    if any(snaps.values()):
        print(f"Sync snapshots refreshed: {snaps}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
