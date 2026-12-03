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
