"""D169: planning the Fyers gap fill (futures contracts, option strikes)."""

from __future__ import annotations

import datetime as dt

from app.core.timeutil import IST
from app.research import fyers_fill as ff
from app.tools.fyers_fill import summary

D = dt.date


def test_monthly_expiries_take_the_last_expiry_of_each_month() -> None:
    e = ["2025-01-02", "2025-01-30", "2025-01-23", "2025-02-27", "2025-02-06"]
    assert ff.monthly_expiries(e) == [D(2025, 1, 30), D(2025, 2, 27)]


def test_front_month_rolls_three_weekdays_before_expiry_like_the_recorder() -> None:
    m = [D(2025, 1, 30), D(2025, 2, 27)]
    assert ff.front_expiry(D(2025, 1, 24), m) == D(2025, 1, 30)  # Fri: 4 weekdays left
    assert ff.front_expiry(D(2025, 1, 27), m) == D(2025, 1, 30)  # Mon: 3 left: kept
    assert ff.front_expiry(D(2025, 1, 28), m) == D(2025, 2, 27)  # Tue: 2 left: rolled
    assert ff.front_expiry(D(2025, 3, 3), m) is None
    assert ff.front_expiry(D(2025, 2, 25), m) is None  # rolled, next month unknown


def test_only_permanent_refusals_are_remembered() -> None:
    assert ff.permanent(ValueError("history: Fyers error -50: Invalid input"))
    assert not ff.permanent(TimeoutError("read timed out"))
    assert not ff.permanent(RuntimeError("503 Service Unavailable"))


def test_future_windows_cover_each_weekday_once() -> None:
    m = [D(2025, 1, 30), D(2025, 2, 27)]
    w = ff.future_windows(m, D(2025, 1, 20), D(2025, 2, 7))
    days = [d for _, ds in w for d in ds]
    assert len(days) == len(set(days)) == 15  # weekdays 20 Jan .. 7 Feb (Feb known ahead)
    assert [e for e, _ in w] == m and all(d.weekday() < 5 for d in days)


def test_future_symbol_matches_fyers() -> None:
    assert ff.future_symbol("NIFTY", D(2025, 3, 27)) == "NSE:NIFTY25MARFUT"


def test_bars_from_reads_columns_and_keeps_only_asked_days() -> None:
    t1 = int(dt.datetime(2025, 3, 3, 9, 15, tzinfo=IST).timestamp())
    t2 = int(dt.datetime(2025, 3, 4, 9, 15, tzinfo=IST).timestamp())
    resp = {
        "columns": ["timestamp", "open", "high", "low", "close", "volume", "open_interest"],
        "candles": [[t1, 1, 2, 0.5, 1.5, 100, 7], [t2, 1, 1, 1, 1, 5, 8], ["bad"]],
    }
    bars = ff.bars_from(resp, {D(2025, 3, 3)})
    assert len(bars) == 1 and bars[0].volume == 100 and bars[0].oi == 7
    assert bars[0].ts == dt.datetime(2025, 3, 3, 3, 45, tzinfo=dt.UTC)


def test_option_plan_puts_the_money_first_and_spans_each_contracts_days() -> None:
    missing = {"2026-11-16": ("2026-11-17", 26000), "2026-11-18": ("2026-11-24", 26100)}
    plan = ff.option_plan(missing, width=1)
    assert len(plan) == 2 * 3 * 2  # 2 expiries x 3 strikes x CE/PE
    first = plan[:4]
    assert {(e, k) for e, k, _, _, _ in first} == {("2026-11-17", 26000), ("2026-11-24", 26100)}
    one = ff.option_plan(
        {"2026-11-18": ("2026-11-24", 26100), "2026-11-20": ("2026-11-24", 26100)}, 0
    )
    assert [(c[3], c[4]) for c in one] == [(D(2026, 11, 18), D(2026, 11, 20))] * 2


def test_atm_rounds_the_median_to_the_strike_step() -> None:
    assert ff.atm([25960.0, 26010.0, 26030.0]) == 26000 and ff.atm([]) is None


def test_summary_counts_requests_in_days() -> None:
    p = {
        "futures": [("NSE:NIFTY25MARFUT", [])] * 12,
        "options": [()] * 30,
        "option_days": ["2026-11-16", "2026-12-01"],
    }
    s = summary(p)
    assert "12 futures" in s and "30 option" in s and "about 5 more day(s)" in s
    assert "nothing left" in summary({"futures": [], "options": [], "option_days": []})


def test_make_plan_finds_missing_futures_days_and_option_days(migrated_engine, tmp_path) -> None:  # type: ignore[no-untyped-def]
    from app.config.loader import load_config
    from app.data.bars import Bar
    from app.data.store import upsert_bars
    from app.research import dhan_options as dh
    from app.research import option_fill as of
    from app.tools.fyers_fill import make_plan

    def at(d: dt.date) -> dt.datetime:
        return dt.datetime.combine(d, dt.time(10, 0), IST).astimezone(dt.UTC)

    traded = [D(2026, 11, d) for d in (13, 16, 17, 18, 19, 20, 23, 24)]
    upsert_bars(
        migrated_engine,
        "INDEX|NIFTY",
        "1m",
        "fyers_hist",
        [Bar(at(d), 26010, 26010, 26010, 26010) for d in traded],
    )
    upsert_bars(
        migrated_engine, "FUTC|NIFTY", "1m", "fyers_hist", [Bar(at(D(2026, 11, 13)), 1, 1, 1, 1, 5)]
    )
    db = dh.connect(tmp_path / "o.db")
    ff.migrate(db)
    of.migrate(db)
    for day in ("2026-11-13", "2026-11-20"):
        db.execute(
            "INSERT INTO days(day, expiry, expiry_src, minutes, file) VALUES (?,?,?,?,?)",
            (day, None, "t", 375, "t"),
        )
    db.executemany(
        "INSERT INTO expiries VALUES (?)", [("2026-10-27",), ("2026-11-17",), ("2026-11-24",)]
    )
    db.commit()
    p = make_plan(db, migrated_engine, load_config(), D(2026, 11, 25), width=0)
    # 20-24 Nov: the recorder had rolled to DEC, which is not in the expired list: left out
    assert p["futures"] == [("NSE:NIFTY26NOVFUT", [D(2026, 11, d) for d in (16, 17, 18, 19)])]
    assert p["option_days"] == [
        "2026-11-16",
        "2026-11-17",
        "2026-11-18",
        "2026-11-19",
        "2026-11-23",
        "2026-11-24",
    ]
    assert {(e, k, ot, a.isoformat(), b.isoformat()) for e, k, ot, a, b in p["options"]} == {
        ("2026-11-17", 26000, 0, "2026-11-16", "2026-11-17"),
        ("2026-11-17", 26000, 1, "2026-11-16", "2026-11-17"),
        ("2026-11-24", 26000, 0, "2026-11-18", "2026-11-24"),
        ("2026-11-24", 26000, 1, "2026-11-18", "2026-11-24"),
    }
    ff.mark(db, "NSE:NIFTY26NOVFUT", "FUT", "2026-11-25", 10, "")
    ff.mark(db, "OPT 2026-11-17 26000 CE", "OPT", "2026-11-25", 10, "")
    p2 = make_plan(db, migrated_engine, load_config(), D(2026, 11, 25), width=0)
    assert p2["futures"] == [] and len(p2["options"]) == 3


def test_refresh_sync_snapshots_respects_token_changes_and_engine(tmp_path) -> None:  # type: ignore[no-untyped-def]
    import os
    import sqlite3
    from types import SimpleNamespace

    from app.tools.fyers_fill import refresh_sync_snapshots

    def make_db(path) -> None:  # type: ignore[no-untyped-def]
        c = sqlite3.connect(path)
        c.execute("CREATE TABLE t (x INTEGER)")
        c.execute("INSERT INTO t VALUES (1)")
        c.commit()
        c.close()

    odb = tmp_path / "options_dhan.db"
    pdb = tmp_path / "platform.db"
    snap = tmp_path / "sync" / "options_dhan.db"
    tok = tmp_path / "sync_token.json"
    bdir = tmp_path / "backups"
    make_db(odb)
    make_db(pdb)
    cfg = SimpleNamespace(database=SimpleNamespace(url=f"sqlite:///{pdb}"))

    # No sync token configured: nothing copied.
    assert refresh_sync_snapshots(
        cfg,
        D(2026, 12, 25),
        fut_added=10,
        opt_added=10,
        options_db=odb,
        snapshot_path=snap,
        token_file=tok,
        backup_dir=bdir,
        is_engine_running=lambda: False,
    ) == {"options": False, "platform": False}
    assert not snap.exists() and not bdir.exists()

    # Sync configured and engine running: options snapshot refreshes, platform skipped.
    tok.write_text("{}", encoding="utf-8")
    assert refresh_sync_snapshots(
        cfg,
        D(2026, 12, 25),
        fut_added=10,
        opt_added=0,
        options_db=odb,
        snapshot_path=snap,
        token_file=tok,
        backup_dir=bdir,
        is_engine_running=lambda: True,
    ) == {"options": True, "platform": False}
    assert snap.exists() and not bdir.exists()

    # Unchanged DBs with snapshot newer than live file: nothing refreshed.
    os.utime(snap, (odb.stat().st_atime + 60, odb.stat().st_mtime + 60))
    assert refresh_sync_snapshots(
        cfg,
        D(2026, 12, 25),
        fut_added=0,
        opt_added=0,
        options_db=odb,
        snapshot_path=snap,
        token_file=tok,
        backup_dir=bdir,
        is_engine_running=lambda: False,
    ) == {"options": False, "platform": False}

    # Engine stopped and futures added: platform backup refreshes; newer options DB refreshes.
    os.utime(odb, (snap.stat().st_atime + 60, snap.stat().st_mtime + 60))
    assert refresh_sync_snapshots(
        cfg,
        D(2026, 12, 25),
        fut_added=5,
        opt_added=0,
        options_db=odb,
        snapshot_path=snap,
        token_file=tok,
        backup_dir=bdir,
        is_engine_running=lambda: False,
    ) == {"options": True, "platform": True}
    assert (bdir / "platform-20261225.db").exists()


def test_fyers_fill_systemd_units_and_setup() -> None:
    from app.config.loader import REPO_ROOT

    svc = (REPO_ROOT / "deploy" / "linux" / "algo-fyers-fill.service").read_text(encoding="utf-8")
    tmr = (REPO_ROOT / "deploy" / "linux" / "algo-fyers-fill.timer").read_text(encoding="utf-8")
    setup = (REPO_ROOT / "deploy" / "linux_setup.sh").read_text(encoding="utf-8")
    assert "ConditionPathExists=/run/algo/vault.env" in svc
    assert "-m app.tools.fyers_fill --auto" in svc
    assert "MemoryMax=450M" in svc
    assert "OnCalendar=*-*-* 16:20:00 Asia/Kolkata" in tmr
    assert "Persistent=false" in tmr
    assert "algo-fyers-fill.timer" in setup


def test_make_plan_keeps_partially_filled_days_until_full_width_is_covered(  # type: ignore[no-untyped-def]
    migrated_engine, tmp_path
) -> None:
    from app.config.loader import load_config
    from app.data.bars import Bar
    from app.data.store import upsert_bars
    from app.research import dhan_options as dh
    from app.research import option_fill as of
    from app.tools.fyers_fill import make_plan

    def at(d: dt.date) -> dt.datetime:
        return dt.datetime.combine(d, dt.time(10, 0), IST).astimezone(dt.UTC)

    traded = [D(2026, 11, d) for d in (13, 16, 17, 18)]
    upsert_bars(
        migrated_engine,
        "INDEX|NIFTY",
        "1m",
        "fyers_hist",
        [Bar(at(d), 26000, 26000, 26000, 26000) for d in traded],
    )
    db = dh.connect(tmp_path / "o.db")
    ff.migrate(db)
    of.migrate(db)
    db.executemany("INSERT INTO expiries VALUES (?)", [("2026-11-17",), ("2026-11-24",)])
    # Base dataset day (not a fill day): never re-queued.
    db.execute(
        "INSERT INTO days(day, expiry, expiry_src, minutes, file) VALUES (?,?,?,?,?)",
        ("2026-11-13", "2026-11-17", "fyers", 375, "base"),
    )
    # Partially filled day: only ATM CE/PE present (missing +/- 50 strikes).
    db.execute(
        "INSERT INTO days(day, expiry, expiry_src, minutes, file) VALUES (?,?,?,?,?)",
        ("2026-11-16", "2026-11-17", "fill", 375, "fyers"),
    )
    ts16 = dh.ist_epoch(D(2026, 11, 16), dt.time(9, 15))
    db.executemany(
        "INSERT INTO bars(strike, ot, ts, o, h, l, c, v, oi, iv, spot, src) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            (26000, 0, ts16, 100, 100, 100, 100, 1, None, None, None, 2),
            (26000, 1, ts16, 100, 100, 100, 100, 1, None, None, None, 2),
        ],
    )
    # Complete fill day: all ATM +/- 1 strikes present -> skipped.
    db.execute(
        "INSERT INTO days(day, expiry, expiry_src, minutes, file) VALUES (?,?,?,?,?)",
        ("2026-11-18", "2026-11-24", "fill", 375, "engine"),
    )
    ts18 = dh.ist_epoch(D(2026, 11, 18), dt.time(9, 15))
    db.executemany(
        "INSERT INTO bars(strike, ot, ts, o, h, l, c, v, oi, iv, spot, src) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            (k, ot, ts18, 100, 100, 100, 100, 1, None, None, None, 1)
            for k in (25950, 26000, 26050)
            for ot in (0, 1)
        ],
    )
    db.commit()
    p = make_plan(db, migrated_engine, load_config(), D(2026, 11, 25), width=1)
    # 2026-11-16 stays in plan for its 4 missing wing contracts; 2026-11-17 is fully missing (6).
    assert p["option_days"] == ["2026-11-16", "2026-11-17"]
    got = {(e, k, ot) for e, k, ot, _, _ in p["options"]}
    assert got == {("2026-11-17", k, ot) for k in (25950, 26000, 26050) for ot in (0, 1)}
    # If 2026-11-17 is removed/covered and only 2026-11-16 remains, ATM CE/PE are skipped.
    db.execute(
        "INSERT INTO days(day, expiry, expiry_src, minutes, file) VALUES (?,?,?,?,?)",
        ("2026-11-17", "2026-11-17", "fill", 375, "fyers"),
    )
    ts17 = dh.ist_epoch(D(2026, 11, 17), dt.time(9, 15))
    db.executemany(
        "INSERT INTO bars(strike, ot, ts, o, h, l, c, v, oi, iv, spot, src) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            (26000, 0, ts17, 100, 100, 100, 100, 1, None, None, None, 2),
            (26000, 1, ts17, 100, 100, 100, 100, 1, None, None, None, 2),
        ],
    )
    db.commit()
    p2 = make_plan(db, migrated_engine, load_config(), D(2026, 11, 25), width=1)
    assert p2["option_days"] == ["2026-11-16", "2026-11-17"]
    assert {(e, k, ot) for e, k, ot, _, _ in p2["options"]} == {
        ("2026-11-17", 25950, 0),
        ("2026-11-17", 25950, 1),
        ("2026-11-17", 26050, 0),
        ("2026-11-17", 26050, 1),
    }
