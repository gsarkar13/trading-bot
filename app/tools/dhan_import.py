"""Import the free 5-year NIFTY option 1-minute history (D117) into data/options_dhan.db.

    sudo algo-tool dhan_import                 all years (2021-2026), ~1 GB on disk
    sudo algo-tool dhan_import --years 2024 2025
    sudo algo-tool dhan_import --status

Downloads one year's file at a time (~100 MB, checked against the published SHA-256),
imports only the NIFTY files, deletes the download. Years already imported are skipped.
Refuses to run 09:00-15:45 IST on weekdays (it uses CPU and disk the engine may need).
Nothing reaches the Lab until `algo-tool dhan_check` has found the prices equal to Fyers'.
"""

from __future__ import annotations

import argparse
import datetime as dt
import sys
from pathlib import Path

from app.core.timeutil import IST
from app.research import dhan_options as dh

CACHE = Path("data") / "cache" / "dhan"


def download(name: str, dest: Path) -> Path:  # pragma: no cover - network
    import httpx2 as httpx

    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    with httpx.stream("GET", f"{dh.RELEASE}/{name}", follow_redirects=True, timeout=120.0) as r:
        r.raise_for_status()
        with part.open("wb") as f:
            for chunk in r.iter_bytes(1 << 20):
                f.write(chunk)
    part.replace(dest)
    return dest


def status(db_path: Path | None = None) -> int:
    db_path = db_path or dh.DB_PATH
    if not db_path.exists():
        print("Nothing imported yet: sudo algo-tool dhan_import")
        return 0
    db = dh.connect(db_path)
    n, a, b = db.execute("SELECT count(*), min(day), max(day) FROM days").fetchone()
    src = dict(db.execute("SELECT expiry_src, count(*) FROM days GROUP BY 1").fetchall())
    files = [r[0] for r in db.execute("SELECT name FROM files ORDER BY name")]
    print(f"NIFTY option history: {n} days, {a} .. {b}, {db_path.stat().st_size / 1e9:.2f} GB")
    print(f"  years imported: {', '.join(f[13:17] for f in files) or 'none'}")
    print(f"  expiries from: Fyers list {src.get('fyers', 0)} days, rule {src.get('rule', 0)}")
    dh.fill_bias(db)
    t = dh.trust_summary(db)
    print(
        f"  Fyers check: {t['contracts']} contracts, {t['minutes']} minutes compared, "
        f"{100 * t['match']:.1f}% agree ({100 * t['identical']:.1f}% identical), "
        f"years {', '.join(t['years']) or '-'}"
    )
    if t["bias_pct"] is not None:
        years = ", ".join(f"{y} {100 * b:+.2f}%" for y, b in t["bias_by_year"].items())
        print(
            f"  Bias (GitHub minus Fyers): Rs {t['bias_rs']:+.2f} = {100 * t['bias_pct']:+.2f}% "
            f"({years}); limit +-{100 * dh.TRUST_MAX_BIAS:.1f}%"
        )
    print(
        "  -> TRUSTED: the Lab prices NIFTY options from it"
        if t["trusted"]
        else f"  -> not trusted yet: the Lab keeps the model "
        f"(needs {dh.TRUST_MIN_CONTRACTS}+ contracts over {dh.TRUST_MIN_YEARS}+ years, "
        f"{100 * dh.TRUST_MIN_MATCH:.0f}% agreeing; run: sudo algo-tool dhan_check)"
    )
    return 0


def gaps_and_fill(do_fill: bool) -> int:  # pragma: no cover - server paths
    from app.config.loader import REPO_ROOT, load_config
    from app.research import option_fill as of
    from app.tools.dhan_check import fill_line, run_fill

    if not dh.DB_PATH.exists():
        print("Nothing imported yet: sudo algo-tool dhan_import")
        return 2
    db = dh.connect()
    today = dt.datetime.now(IST).date()
    from app.db.session import make_engine

    cfg = load_config()
    eng = make_engine(cfg.database.url, cfg.database.sqlite_busy_timeout_ms)
    g = of.gaps(db, today, of.holidays(REPO_ROOT / "config" / "calendar"), of.traded_days(eng))
    print(
        f"Trading days with no data: {len(g['missing_days'])}"
        + (
            f" ({', '.join(g['missing_days'][:12])}{' ...' if len(g['missing_days']) > 12 else ''})"
            if g["missing_days"]
            else ""
        )
    )
    print(
        f"Weekdays with no data that are most likely NSE holidays (no index data either, or "
        f"no holiday list for that year): "
        f"{len(g['probably_holidays'])}"
    )
    print(f"Short days (< 370 minutes): {len(g['short_days'])}")
    print(f"Minutes with fewer than 42 strikes: {g['thin_minutes']:,}")
    print(f"Data set ends; new days needed from: {g['tail_from']}")
    src = dict(db.execute("SELECT src, count(*) FROM bars GROUP BY src").fetchall())
    print(
        "Minutes by source: "
        + ", ".join(f"{of.SRC_NAME.get(k, k)} {v:,}" for k, v in sorted(src.items()))
    )
    if do_fill:
        print(fill_line(run_fill(db, load_config())))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="algo-tool dhan_import")
    ap.add_argument("--years", nargs="*", type=int, default=list(range(2021, 2027)))
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--gaps", action="store_true", help="missing days / minutes, no changes")
    ap.add_argument("--fill", action="store_true", help="fill gaps now (only once trusted)")
    ap.add_argument("--again", action="store_true", help="re-import years already done")
    a = ap.parse_args(argv)
    if a.status:
        return status()
    if a.gaps or a.fill:
        return gaps_and_fill(a.fill)
    now = dt.datetime.now(IST)
    if now.weekday() < 5 and dt.time(9, 0) <= now.time() <= dt.time(15, 45):
        print("Not during market hours (09:00-15:45 IST): run it after 15:45.")
        return 2
    print(
        "Opening the option history (first time after an update: builds an index, minutes)",
        flush=True,
    )
    db = dh.connect()
    done = {r[0] for r in db.execute("SELECT name FROM files")}
    for y in a.years:
        name = f"dhan_rolling_{y}.tar"
        if name not in dh.SHA256:
            print(f"{y}: no such file in the release")
            continue
        if name in done and not a.again:
            print(f"{y}: already imported")
            continue
        path = CACHE / name
        print(f"{y}: downloading {name} ...", flush=True)
        try:
            download(name, path)
        except Exception as e:  # pragma: no cover - network
            print(f"{y}: download failed: {type(e).__name__}: {e}")
            return 1
        got = dh.sha256(path)
        if got != dh.SHA256[name]:
            print(f"{y}: checksum does not match the published one: refused")
            path.unlink(missing_ok=True)
            return 1
        r = dh.import_tar(db, path, name)
        db.execute(
            "INSERT OR REPLACE INTO files VALUES (?,?,?)",
            (name, got, dt.datetime.now(IST).isoformat(timespec="seconds")),
        )
        db.commit()
        path.unlink(missing_ok=True)
        print(f"{y}: {r['files']} files, {r['rows']:,} option minutes", flush=True)
    print("Mapping days to expiries and checking expiry days ...", flush=True)
    counts = dh.assign_expiries(db, dh.rule_from_specs(db))
    sanity = dh.expiry_day_sanity(db)
    print(
        f"Expiries: {counts['fyers']} days from Fyers' list, {counts['rule']} from the rule. "
        f"Expiry-day check: {sanity['fits']} days fit, {sanity['odd']} odd."
    )
    db.close()
    print()
    status()
    print("\nNext (with a Fyers login, any day): sudo algo-tool dhan_check")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
