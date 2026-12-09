"""Flattrade history download and Flattrade-vs-Fyers backtests (D105)."""

from __future__ import annotations

import datetime as dt
from collections import Counter
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import Engine

from app.core.timeutil import IST
from app.data.bars import Bar
from app.data.store import load_bars, upsert_bars
from app.research.dataset import BROKER_SOURCES, load_dataset
from app.research.lab.catalog import StrategyDef
from app.research.lab.runner import Metrics, StratResult
from app.tools.backfill_flattrade import backfill
from app.tools.lab_compare import compare, full_days, period, summary


def session(day: dt.date, base: float = 26000.0, n: int = 375) -> list[Bar]:
    t0 = dt.datetime.combine(day, dt.time(9, 15), IST).astimezone(dt.UTC)
    return [
        Bar(t0 + dt.timedelta(minutes=i), base + i, base + i + 1, base + i - 1, base + i, 0, None)
        for i in range(n)
    ]


def test_backfill_walks_back_until_flattrade_runs_out(migrated_engine: Engine) -> None:
    have = {dt.date(2026, 12, 8), dt.date(2026, 12, 7), dt.date(2026, 12, 4)}  # 12-03: holiday
    asked: list[tuple[str, dt.date]] = []

    def history(sym: str, res: str, a: dt.date, b: dt.date) -> list[Bar]:
        asked.append((sym, a))
        return session(a) if a in have or a == dt.date(2026, 12, 2) else []

    upsert_bars(
        migrated_engine, "INDEX|NIFTY", "1m", "flattrade_hist", session(dt.date(2026, 12, 7))
    )
    r = backfill(migrated_engine, history, None, dt.date(2026, 12, 8), log=lambda s: None)
    assert r["first_day"] == "2026-12-02" and r["last_day"] == "2026-12-08"
    assert "2026-12-03" in r["empty_weekdays"]  # a one-day gap does not stop it
    assert r["stopped"].startswith("no data for 7 weekdays")
    assert ("NSE:NIFTY50-INDEX", dt.date(2026, 12, 7)) not in asked  # already stored
    assert all(a.weekday() < 5 for _, a in asked)
    stored = load_bars(migrated_engine, "INDEX|NIFTY", "1d", "flattrade_hist")
    assert len(stored) == 3  # one daily bar per downloaded day (12-07 was already there)


def test_backfill_stops_on_an_expired_session(migrated_engine: Engine) -> None:
    from app.adapters.base import AuthExpiredError

    def history(sym: str, res: str, a: dt.date, b: dt.date) -> list[Bar]:
        raise AuthExpiredError("Flattrade session expired: log in again")

    r = backfill(migrated_engine, history, None, dt.date(2026, 12, 8), log=lambda s: None)
    assert r["stopped"] == "session expired" and r["days"] == {}


def test_backtest_data_can_come_from_one_broker(migrated_engine: Engine) -> None:
    day = dt.date(2026, 12, 8)
    upsert_bars(migrated_engine, "INDEX|NIFTY", "1m", "fyers_hist", session(day, 26000))
    upsert_bars(migrated_engine, "INDEX|NIFTY", "1m", "flattrade_hist", session(day, 26100))
    upsert_bars(migrated_engine, "FUTC|NIFTY", "1m", "fyers_hist", session(day, 26050))

    def first_close(src: str) -> float:
        ds = load_dataset(
            migrated_engine,
            ("NIFTY",),
            day,
            day,
            with_options=False,
            sources=BROKER_SOURCES[src],
        )
        return ds.per_underlying["NIFTY"].bars[0].close

    assert first_close("fyers") == 26000 and first_close("flattrade") == 26100
    assert first_close("all") == 26000  # both stored: Fyers wins, as before
    ds = load_dataset(
        migrated_engine,
        ("NIFTY",),
        day,
        day,
        with_options=False,
        sources=BROKER_SOURCES["flattrade"],
    )
    assert len(ds.per_underlying["NIFTY"].futures) == 375  # futures fill in from Fyers


def test_compared_period_leaves_room_for_warm_up() -> None:
    days = [dt.date(2026, 6, 1) + dt.timedelta(days=i) for i in range(200)]
    fy = set(days)
    ft = set(days[30:]) - {days[150]}
    a, b, one_side = period(fy, ft, None, None)
    assert a == days[30] + dt.timedelta(days=45) and b == days[-1]
    assert one_side == [days[150]]
    with pytest.raises(SystemExit):
        period(fy, set(days[190:]), None, None)
    with pytest.raises(SystemExit):
        period(fy, set(), None, None)


def test_full_days_counts_only_complete_sessions(migrated_engine: Engine) -> None:
    upsert_bars(
        migrated_engine,
        "INDEX|NIFTY",
        "1m",
        "flattrade_hist",
        session(dt.date(2026, 12, 8)) + session(dt.date(2026, 12, 7), n=200),
    )
    assert full_days(migrated_engine, "flattrade_hist", None, None) == {dt.date(2026, 12, 8)}


def _res(sid: str, entries: list[str], net: float, verdict: str) -> StratResult:
    sd = StrategyDef(sid, sid, "fam", "", lambda: None)  # type: ignore[arg-type,return-value]
    trades: list[Any] = [
        SimpleNamespace(entry_at=dt.datetime.fromisoformat(e), direction="LONG_CE") for e in entries
    ]
    r = StratResult(sd, trades, len(trades), Counter())
    r.all_ = Metrics(
        trades=len(trades), net=net, win_rate=0.5, expectancy=net / max(1, len(trades))
    )
    r.verdict = verdict
    return r


def test_compare_lines_up_trades_and_pnl_per_strategy() -> None:
    e = ["2026-12-01T04:00:00+00:00", "2026-12-02T05:00:00+00:00"]
    ft = [_res("a", e, 1000, "Candidate"), _res("b", e[:1], -500, "Not enough trades")]
    fy = [_res("a", e, 1000, "Candidate"), _res("b", e[1:], 300, "Candidate")]
    rows = compare(ft, fy)
    assert rows[0]["id"] == "b" and rows[0]["net_diff"] == -800 and rows[0]["same_trades_pct"] == 0
    a = next(r for r in rows if r["id"] == "a")
    assert a["same_trades_pct"] == 100.0 and a["only_flattrade"] == a["only_fyers"] == 0
    s = summary(rows)
    assert s["identical_trades"] == 1 and s["same_verdict"] == 1
    assert s["trades_flattrade"] == 3 and s["same_trades_pct"] == 66.7


def test_daily_bars_are_shared_so_pivots_match_across_brokers(migrated_engine: Engine) -> None:
    # D106: the official daily close (Fyers' stored bar) is used whichever minutes are chosen
    day = dt.date(2026, 12, 8)
    upsert_bars(migrated_engine, "INDEX|NIFTY", "1m", "flattrade_hist", session(day, 26100))
    official = Bar(dt.datetime(2026, 12, 8, tzinfo=dt.UTC), 26100, 26480, 26090, 26477.5, 0)
    upsert_bars(migrated_engine, "INDEX|NIFTY", "1d", "fyers_hist", [official])
    ds = load_dataset(
        migrated_engine,
        ("NIFTY",),
        day,
        day,
        with_options=False,
        sources=BROKER_SOURCES["flattrade"],
    )
    assert ds.per_underlying["NIFTY"].daily[day].close == 26477.5


def test_compare_uses_the_longest_unbroken_stretch() -> None:
    # D107: Flattrade had 11-19 Dec 2025, then nothing until 11 May, then a hole 26 Jun-3 Jul
    def weekdays(a: dt.date, b: dt.date) -> set[dt.date]:
        return {
            a + dt.timedelta(days=i)
            for i in range((b - a).days + 1)
            if (a + dt.timedelta(days=i)).weekday() < 5
        }

    fy = weekdays(dt.date(2025, 12, 1), dt.date(2026, 12, 9))
    ft = (
        weekdays(dt.date(2025, 12, 11), dt.date(2025, 12, 19))
        | weekdays(dt.date(2026, 5, 11), dt.date(2026, 6, 25))
        | weekdays(dt.date(2026, 7, 6), dt.date(2026, 12, 9))
    )
    a, b, one_side = period(fy, ft, None, None)
    assert a == dt.date(2026, 7, 6) + dt.timedelta(days=45) and b == dt.date(2026, 12, 9)
    assert one_side == []
