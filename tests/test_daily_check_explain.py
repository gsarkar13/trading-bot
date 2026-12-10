"""Daily check explains a late paper exit by the candle the live feed saw (D112)."""

from __future__ import annotations

import datetime as dt

from sqlalchemy import Engine

from app.data.bars import Bar
from app.data.store import upsert_bars
from app.research.daily_check import explain_exit_times
from app.research.twin import Diff, TwinTrade

DAY = dt.date(2026, 12, 10)
T = dt.datetime(2026, 12, 10, 7, 20, tzinfo=dt.UTC)  # 12:50 IST


def trade(exit_at: dt.datetime) -> TwinTrade:
    return TwinTrade(
        "vol_engulf_5m",
        "LONG_PE",
        T - dt.timedelta(hours=2),
        exit_at,
        "TARGET",
        "target",
        None,
        None,
        None,
        None,
        None,
        None,
        None,
    )


def test_a_wick_only_the_official_candle_has_is_named(migrated_engine: Engine) -> None:
    upsert_bars(
        migrated_engine,
        "INDEX|NIFTY",
        "1m",
        "flattrade_hist",
        [Bar(T, 25900, 25905, 25870.0, 25890, 0)],
    )
    upsert_bars(
        migrated_engine,
        "INDEX|NIFTY",
        "1m",
        "flattrade_ws",
        [Bar(T, 25900, 25904, 25876.5, 25890, 0)],
    )
    late = Diff(
        "MATCH_DIFFERS",
        "vol_engulf_5m",
        str(DAY),
        "EXIT_TIME_DIFFERS",
        "exit 13:08 vs 12:50",
        trade(T + dt.timedelta(minutes=18)),
        trade(T),
    )
    same = Diff("MATCH", "x", str(DAY), "MATCH", "", trade(T), trade(T))
    [a, b] = explain_exit_times(migrated_engine, DAY, [late, same])
    assert a.category == "FEED_MISSED_WICK" and "missed a 6.5-pt wick" in a.detail
    assert "official candle 25870.00-25905.00" in a.detail and b is same
