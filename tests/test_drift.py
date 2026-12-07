"""Drift monitor (D94): a strategy whose paper results fall far below its backtest is
switched off; normal results leave it on."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

from sqlalchemy import Engine, update
from sqlalchemy.orm import Session

from app.config.loader import load_config
from app.data.store import upsert_bars
from app.db.models import Position, StrategyRow, Trade
from app.db.seed import sync_strategies_table
from tests.test_twin import synthetic

SID = "ema9_21_15m"


def _store(db: Engine, days: int = 130) -> dt.date:
    ds, tdays = synthetic(days, seed=11)
    u = ds.per_underlying["NIFTY"]
    upsert_bars(db, "INDEX|NIFTY", "1m", "fyers_hist", u.bars)
    upsert_bars(db, "FUTC|NIFTY", "1m", "fyers_hist", list(u.futures.values()))
    upsert_bars(db, "INDEX|INDIAVIX", "1m", "fyers_hist", ds.vix_1m)
    with Session(db) as s:
        sync_strategies_table(s, dt.datetime.now(dt.UTC))
        s.execute(update(StrategyRow).where(StrategyRow.id == SID).values(active=True))
        s.commit()
    return tdays[-1]


def _paper(db: Engine, day: dt.date, net: float, n: int = 20) -> None:
    t0 = dt.datetime.combine(day, dt.time(5, 0), dt.UTC) - dt.timedelta(days=n)
    with Session(db) as s:
        for i in range(n):
            uid, at = f"P{i:05d}", t0 + dt.timedelta(days=i)
            s.add(
                Position(
                    position_uid=uid,
                    instance_id="LAP1",
                    book=f"SHADOW:{SID}",
                    mode="PAPER",
                    broker="paper",
                    strategy_id=SID,
                    instrument_key="OPT|NIFTY|2026-06-02|24000|CE",
                    product="MIS",
                    state="CLOSED",
                    qty_open=0,
                    opened_at=at,
                    closed_at=at,
                )
            )
            s.add(
                Trade(
                    position_uid=uid,
                    strategy_id=SID,
                    book=f"SHADOW:{SID}",
                    instrument_key="OPT|NIFTY|2026-06-02|24000|CE",
                    entry_at=at,
                    exit_at=at + dt.timedelta(minutes=30),
                    qty=65,
                    entry_price=Decimal(100),
                    exit_price=Decimal(100),
                    gross_pnl=Decimal(str(net)),
                    charges={},
                    charges_total=Decimal(0),
                    net_pnl=Decimal(str(net)),
                    charges_table_version="t",
                )
            )
        s.commit()


def _active(db: Engine) -> bool:
    with Session(db) as s:
        row = s.get(StrategyRow, SID)
        return bool(row and row.active)


def test_far_below_the_backtest_is_paused(migrated_engine: Engine) -> None:
    from app.engine.drift import check_drift

    day = _store(migrated_engine)
    _paper(migrated_engine, day, -6000.0)
    [r] = [x for x in check_drift(migrated_engine, load_config(), day) if x.strategy == SID]
    assert r.bt_n >= 20 and r.paused, r
    assert not _active(migrated_engine)


def test_normal_results_stay_on(migrated_engine: Engine) -> None:
    from app.engine.drift import check_drift

    day = _store(migrated_engine)
    _paper(migrated_engine, day, 800.0)
    [r] = [x for x in check_drift(migrated_engine, load_config(), day) if x.strategy == SID]
    assert not r.paused and _active(migrated_engine)


def test_too_few_trades_does_nothing(migrated_engine: Engine) -> None:
    from app.engine.drift import check_drift

    day = _store(migrated_engine, days=60)
    _paper(migrated_engine, day, -6000.0, n=5)
    [r] = [x for x in check_drift(migrated_engine, load_config(), day) if x.strategy == SID]
    assert not r.paused and "under 20" in r.note and _active(migrated_engine)
