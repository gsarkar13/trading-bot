"""Live trade tab: today's trades with prices and levels, and the option's candles."""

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
from tests.engine_harness import OPT, Harness, activate, ist

PW = "correct horse battery"


def client(db: Engine, tmp: Path, history_calls: list[str]) -> tuple[Harness, TestClient]:
    activate(db)
    h = Harness(db, tmp)

    def hist(k: InstrumentKey, day: dt.date) -> list[Bar]:
        history_calls.append(k.canonical)
        t0 = ist(9, 58).astimezone(dt.UTC)
        return [
            Bar(t0, 118.0, 119.0, 117.5, 118.5, 10),
            Bar(t0 + dt.timedelta(minutes=1), 118.5, 121.0, 118.0, 120.0, 12),
        ]

    auth = Auth(hash_password(PW), tmp / "local.token")
    app = create_app(ApiContext(h.cfg, db, h.engine, auth, option_history=hist))
    c = TestClient(app)
    assert c.post("/api/login", json={"password": PW}).status_code == 200
    return h, c


def test_open_trade_then_closed_trade(migrated_engine: Engine, tmp_path: Path) -> None:
    calls: list[str] = []
    h, c = client(migrated_engine, tmp_path, calls)
    h.strategy.script[ist(10, 0).astimezone(dt.UTC)] = ("LONG_CE", 24000, 23985, 24030)
    asyncio.run(h.minute(10, 0, 24000))
    asyncio.run(h.option("125.00", "125.40"))

    rows = c.get("/api/live").json()
    assert [r["book"] for r in rows] == ["PAPER"]  # shadow books hidden by default
    r = rows[0]
    assert r["open"] and r["strategy"] == "pdh_pdl_breakout" and r["key"] == OPT.canonical
    assert r["direction"] == "LONG_CE" and r["underlying"] == "NIFTY"
    assert r["entry"] == 120.5 and r["ltp"] == 125.0 and r["qty"] == 65
    assert r["unrealized"] == round((125.0 - 120.5) * 65, 2)  # marked at the bid
    assert r["stop_underlying"] == 23985 and r["target_underlying"] == 24030
    assert r["backstop"] > 0 and r["exit"] is None and r["checklist"]
    assert len(c.get("/api/live?shadow=true").json()) == 2

    oc = c.get(f"/api/option-candles?key={OPT.canonical}").json()
    times = [b["time"] for b in oc["bars"]]
    assert times == sorted(times) and len(times) >= 3  # 2 from history + live ones
    assert oc["bars"][0]["open"] == 118.0 and oc["ltp"] == 125.0
    c.get(f"/api/option-candles?key={OPT.canonical}")
    assert len(calls) == 1  # cached: a chart left open doesn't hammer the broker

    async def close() -> None:
        await h.option("131.00", "131.40")
        await h.index(24031, ist(10, 1, 10))  # target on the index
        await h.engine.on_timer()

    asyncio.run(close())
    r = c.get("/api/live").json()[0]
    assert not r["open"] and r["exit"]["price"] == 131.0 and r["exit"]["net"] < r["exit"]["gross"]
    assert r["entry"] == 120.5


def test_option_candles_reject_non_options(migrated_engine: Engine, tmp_path: Path) -> None:
    _, c = client(migrated_engine, tmp_path, [])
    assert c.get("/api/option-candles?key=INDEX|NIFTY").status_code == 400
    assert c.get("/api/option-candles?key=garbage").status_code == 400
    assert c.post("/api/logout", headers={"X-Algo": "1"}).status_code == 200
    assert c.get("/api/live").status_code == 401


def test_dashboard_requests_never_take_the_last_slots() -> None:
    from app.core.ratelimit import RateLimiter

    t = [0.0]
    rl = RateLimiter(3, 20, clock=lambda: t[0])
    assert rl.try_acquire(reserve_per_minute=15)  # 1 used, 19 free
    t[0] += 1.1
    for _ in range(4):
        rl.record()  # the engine's own requests
        t[0] += 0.4
    assert not rl.try_acquire(reserve_per_minute=15)  # 5 used: 15 must stay free
    assert rl.try_acquire(reserve_per_minute=10)


def test_background_history_is_skipped_when_busy(tmp_path: Path) -> None:
    import pytest

    from app.adapters.base import RateLimitedError
    from app.adapters.fyers.client import FyersClient
    from app.core.ratelimit import RateLimiter

    calls: list[dict[str, object]] = []

    class M:
        def __init__(self, **_: object) -> None:
            pass

        def history(self, data: dict[str, object]) -> dict[str, object]:
            calls.append(data)
            return {"s": "ok", "candles": []}

    rl = RateLimiter(3, 20)
    c = FyersClient("APP-100", "tok", rl, tmp_path, model_factory=M)
    for _ in range(6):
        rl.record()
    with pytest.raises(RateLimitedError):
        c.history("NSE:X", "1", dt.date(2026, 12, 2), dt.date(2026, 12, 2), background=True)
    assert calls == []
