"""Free charts: candles for any index or option, and the option search's strikes."""

from __future__ import annotations

import asyncio
import datetime as dt
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import Engine

from app.api.auth import Auth, hash_password
from app.api.server import ApiContext, create_app
from app.core.types import InstrumentKey
from app.data.bars import Bar
from app.data.store import upsert_bars
from tests.engine_harness import DAY, OPT, Harness, activate, ist

M = dt.timedelta(minutes=1)
PW = "pw-1234567890"


def client(db: Engine, tmp: Path, calls: list[dt.date]) -> tuple[Harness, TestClient]:
    activate(db)
    h = Harness(db, tmp)

    def hist(k: InstrumentKey, day: dt.date) -> list[Bar]:
        calls.append(day)
        t0 = dt.datetime.combine(day, dt.time(9, 15), dt.timezone(dt.timedelta(hours=5.5)))
        return [
            Bar(t0.astimezone(dt.UTC) + i * M, 100 + i, 101 + i, 99 + i, 100.5 + i, 50)
            for i in range(10)
        ]

    c = TestClient(
        create_app(
            ApiContext(h.cfg, db, h.engine, Auth(hash_password(PW), tmp / "t"), option_history=hist)
        )
    )
    c.post("/api/login", json={"password": PW})
    return h, c


def test_index_bars_carry_the_futures_volume(migrated_engine: Engine, tmp_path: Path) -> None:
    _, c = client(migrated_engine, tmp_path, [])
    idx = [
        Bar(ist(10, 0) + i * M, 24000 + i, 24001 + i, 23999 + i, 24000.5 + i, 0) for i in range(15)
    ]
    fut = [Bar(b.ts, b.open, b.high, b.low, b.close, 1000 + i) for i, b in enumerate(idx)]
    upsert_bars(migrated_engine, "INDEX|NIFTY", "1m", "fyers_hist", idx)
    upsert_bars(migrated_engine, "FUTC|NIFTY", "1m", "fyers_hist", fut)
    one = c.get("/api/bars?key=INDEX|NIFTY&tf=1&days=1").json()
    assert len(one["bars"]) == 15 and one["bars"][3]["volume"] == 1003
    five = c.get("/api/bars?key=INDEX|NIFTY&tf=5&days=1").json()["bars"]
    assert len(five) == 3 and five[0]["volume"] == sum(1000 + i for i in range(5))
    assert five[0]["open"] == 24000 and five[0]["close"] == 24004.5
    daily = c.get("/api/bars?key=INDEX|NIFTY&tf=D&days=5").json()["bars"]
    assert len(daily) == 1 and daily[0]["high"] == 24015
    assert c.get("/api/bars?key=INDEX|NIFTY&tf=2").status_code == 400
    assert c.get("/api/bars?key=INDEX|SENSEX").status_code == 400


def test_option_bars_from_history_and_live_quotes(migrated_engine: Engine, tmp_path: Path) -> None:
    calls: list[dt.date] = []
    h, c = client(migrated_engine, tmp_path, calls)
    h.strategy.script[ist(10, 0).astimezone(dt.UTC)] = ("LONG_CE", 24000, 23985, 24030)
    asyncio.run(h.minute(10, 0, 24000))
    asyncio.run(h.option("125.00", "125.40"))  # traded today: the engine builds its candles
    r = c.get(f"/api/bars?key={OPT.canonical}&tf=1&days=2").json()
    assert calls and all(d.weekday() < 5 for d in calls)
    times = [b["time"] for b in r["bars"]]
    assert times == sorted(times) and len(times) >= 11  # history + the live minute
    c.get(f"/api/bars?key={OPT.canonical}&tf=1&days=2")
    assert len(calls) == len(set(calls))  # cached: no second round of requests


def test_option_strikes_around_the_money(migrated_engine: Engine, tmp_path: Path) -> None:
    h, c = client(migrated_engine, tmp_path, [])
    asyncio.run(h.index(24010, ist(10, 0)))
    s = c.get("/api/option-strikes?u=NIFTY").json()
    assert s["spot"] == 24010 and s["expiries"]
    e = s["expiries"][0]
    assert e["date"] >= DAY.isoformat() and 24000 in e["strikes"]
    assert c.get("/api/option-strikes?u=SENSEX").status_code == 400
