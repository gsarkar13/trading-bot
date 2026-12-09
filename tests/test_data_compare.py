"""The market-data comparison tool (D104)."""

from __future__ import annotations

import datetime as dt

from sqlalchemy import Engine

from app.adapters.base import TickData
from app.core.types import InstrumentKey
from app.data.bars import Bar
from app.data.store import upsert_bars
from app.services.recorder import store_ticks
from app.tools.data_compare import run, show

DAY = dt.date(2026, 12, 9)
T0 = dt.datetime(2026, 12, 9, 3, 45, tzinfo=dt.UTC)  # 09:15 IST


def bars(n: int, shift: float = 0.0, skip: int | None = None) -> list[Bar]:
    out = []
    for i in range(n):
        if i == skip:
            continue
        c = 26000 + i + shift
        out.append(Bar(T0 + dt.timedelta(minutes=i), c - 1, c + 1, c - 2, c, 10, None))
    return out


def test_compares_brokers_and_live_candles_and_tick_delays(
    migrated_engine: Engine, capsys: object
) -> None:
    db = migrated_engine
    upsert_bars(db, "INDEX|NIFTY", "1m", "flattrade_hist", bars(375))
    upsert_bars(db, "INDEX|NIFTY", "1m", "fyers_hist", bars(375))
    upsert_bars(db, "INDEX|NIFTY", "1m", "flattrade_ws", bars(375, skip=100))
    k = InstrumentKey.index("NIFTY")
    store_ticks(
        db,
        [
            TickData(
                key=k,
                exchange_ts=T0 + dt.timedelta(seconds=s),
                received_ts=T0 + dt.timedelta(seconds=s, milliseconds=300),
                ltp=1,
            )
            for s in (0, 1, 2, 200)
        ],
        "flattrade",
    )
    r = run(db, DAY)
    acc = r["pairs"]["Flattrade vs Fyers (official minutes)"]["INDEX|NIFTY"]
    assert acc["common"] == 375 and acc["close_equal_pct"] == 100.0
    live = r["pairs"]["Flattrade live-built vs Flattrade official"]["INDEX|NIFTY"]
    assert live["missing_in_a_count"] == 1 and live["missing_in_a"] == ["10:55"]
    t = r["ticks"]["INDEX|NIFTY"]
    assert t["ticks"] == 4 and t["delay_median_s"] == 0.3 and t["silences_over_60s"] == 1
    assert t["source"] == ["flattrade"]
    show(r)
    assert "same close 100.0%" in capsys.readouterr().out  # type: ignore[attr-defined]
