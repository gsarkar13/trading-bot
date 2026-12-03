"""Pre-open (09:00-09:15) prices must never reach the strategies (found live, 3 Dec)."""

from __future__ import annotations

import asyncio
import datetime as dt
from pathlib import Path

from sqlalchemy import Engine

from app.config.schema import Ema200HammerParams, PdhPdlParams, PlatformConfig, StrategyEntry
from app.engine.engine import Slot
from app.strategies.ema200_hammer import Ema200HammerRvolOi
from app.strategies.pdh_pdl import PdhPdlBreakout
from tests.engine_harness import Harness, activate, ist


def test_preopen_ticks_build_no_candles_for_strategies(
    migrated_engine: Engine, tmp_path: Path
) -> None:
    activate(migrated_engine)
    cfg = PlatformConfig(
        strategies=(
            StrategyEntry(id="pdh_pdl_breakout", active=True),
            StrategyEntry(id="ema200_hammer_rvol_oi"),
        )
    )
    h = Harness(migrated_engine, tmp_path, cfg=cfg)
    # the real plugins, whose 15-minute aggregator refuses candles before 09:15
    ema = Ema200HammerRvolOi(Ema200HammerParams(), "x")
    pdh = PdhPdlBreakout(PdhPdlParams(), "y")
    h.engine.slots = [
        Slot("pdh_pdl_breakout", pdh, cfg.strategies[0], 0),
        Slot("ema200_hammer_rvol_oi", ema, cfg.strategies[1], 10**9),
    ]
    alerts: list[str] = []
    h.engine.alerts.emit = lambda lvl, cat, msg, data=None: alerts.append(msg)  # type: ignore[method-assign]

    async def go() -> None:
        for m in range(0, 15):  # pre-open
            await h.minute(9, m, 24000 + m)
        assert h.engine.slots[0].seen == 0 and "NIFTY" not in h.engine.last_bar
        await h.minute(9, 15, 24020)
        await h.minute(9, 16, 24021)

    asyncio.run(go())  # an exception here is what the engine logged on every pre-open candle
    assert h.engine.last_bar["NIFTY"].ts == ist(9, 16).astimezone(dt.UTC) or h.engine.last_bar[
        "NIFTY"
    ].ts == ist(9, 16)
    assert h.engine.slots[0].seen == 2
    assert not any("error" in a.lower() for a in alerts)


def test_charts_skip_stored_preopen_candles(migrated_engine: Engine, tmp_path: Path) -> None:
    """The recorder stores 09:00-09:14 candles; every chart must still load (3 Dec: the
    strategy chart answered 500 because its 15-minute logic refuses times before 09:15)."""
    from fastapi.testclient import TestClient

    from app.api.auth import Auth, hash_password
    from app.api.server import ApiContext, create_app
    from app.data.bars import Bar
    from app.data.store import upsert_bars
    from tests.engine_harness import DAY

    activate(migrated_engine)
    h = Harness(migrated_engine, tmp_path)
    m = dt.timedelta(minutes=1)
    prev = DAY - dt.timedelta(days=1)
    rows = [Bar(ist(9, 15, d=prev) + i * m, 24000, 24010, 23990, 24000, 0) for i in range(375)]
    rows += [Bar(ist(9, 0) + i * m, 24100, 24110, 24090, 24100, 0) for i in range(15)]  # pre-open
    rows += [Bar(ist(9, 15) + i * m, 24100, 24110, 24090, 24100, 0) for i in range(20)]
    upsert_bars(migrated_engine, "INDEX|NIFTY", "1m", "fyers_ws", rows)
    upsert_bars(
        migrated_engine,
        "FUTC|NIFTY",
        "1m",
        "fyers_ws",
        [Bar(b.ts, b.open, b.high, b.low, b.close, 500) for b in rows],
    )
    c = TestClient(
        create_app(
            ApiContext(
                h.cfg,
                migrated_engine,
                h.engine,
                Auth(hash_password("pw-1234567890"), tmp_path / "t"),
            )
        )
    )
    c.post("/api/login", json={"password": "pw-1234567890"})
    for url in (
        "/api/strategy-chart?sid=ema200_hammer_rvol_oi&u=NIFTY&tf=1&days=1",
        "/api/strategy-chart?sid=pdh_pdl_breakout&u=NIFTY&tf=5&days=2",
        "/api/candles?u=NIFTY&tf=15",
        "/api/candles?u=NIFTY&tf=1",
        "/api/bars?key=INDEX|NIFTY&tf=5&days=2",
    ):
        r = c.get(url)
        assert r.status_code == 200, (url, r.text)
        bars = r.json()["bars"]
        assert all(b["time"] >= int(ist(9, 15, d=prev).timestamp()) for b in bars)
        assert not any(
            int(ist(9, 0).timestamp()) <= b["time"] < int(ist(9, 15).timestamp()) for b in bars
        ), url
