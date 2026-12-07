"""The test pilot (D89): a paper-only exerciser that trades in the TEST book only."""

from __future__ import annotations

import asyncio
import datetime as dt
from pathlib import Path

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from app.config.loader import load_config
from app.config.schema import PilotParams, PlatformConfig, StrategyEntry
from app.data.bars import Bar
from app.db.models import EventLog, RiskState
from app.engine.engine import Slot
from app.strategies.base import MarketView, OpenPosition
from app.strategies.test_pilot import PilotStrategy
from tests.engine_harness import Harness, activate, ist
from tests.test_engine import outcomes, trades


def view(h: int, m: int, close: float = 24000.0) -> MarketView:
    ts = ist(h, m).astimezone(dt.UTC)  # the candle h:m; it closes (and is seen) at h:m+1
    return MarketView(
        underlying="NIFTY",
        now=ts + dt.timedelta(minutes=1),
        bar=Bar(ts, close, close, close, close),
        futures_bar=None,
        prior_day=None,
        oi_pulse=None,
    )


def test_signals_every_30_minutes_alternating_and_trails_to_breakeven() -> None:
    p = PilotStrategy(PilotParams(), "h")
    fired = {
        (h, m): p.on_candle("1m", view(h, m))
        for h, m in ((9, 44), (9, 59), (10, 14), (10, 15), (14, 14), (14, 44))
    }
    assert [s.direction for s in fired[(9, 44)]] == ["LONG_CE"]  # seen at 09:45
    assert fired[(9, 59)] == []  # 10:00 is not on the 30-minute grid
    assert [s.direction for s in fired[(10, 14)]] == ["LONG_PE"]  # 10:15, alternates
    assert [s.direction for s in fired[(14, 14)]] == ["LONG_CE"]  # 14:15, on the grid
    assert fired[(10, 15)] == [] and fired[(14, 44)] == []  # off-grid / 14:45 is after 14:30
    s = fired[(9, 44)][0]
    assert float(s.stop_underlying) == 23980 and float(s.target_underlying or 0) == 24030
    pos = OpenPosition("LONG_CE", 24000, 23980, 24030, 20, ist(9, 45))
    assert p.exit_logic(pos, view(9, 50, 24010)).action == "HOLD"
    trail = p.exit_logic(pos, view(9, 51, 24021))
    assert trail.action == "TRAIL" and float(trail.new_stop_underlying or 0) == 24000


def test_trades_only_in_the_test_book_without_breakers_or_telegram(
    migrated_engine: Engine, tmp_path: Path
) -> None:
    activate(migrated_engine, "test_pilot")
    cfg = PlatformConfig(strategies=(StrategyEntry(id="test_pilot", active=True),))
    h = Harness(migrated_engine, tmp_path, cfg=cfg)
    h.engine.slots = [Slot("test_pilot", PilotStrategy(PilotParams(), "h"), cfg.strategies[0], 0)]

    async def go() -> None:
        await h.minute(10, 14, 24000)  # seen at 10:15: on the grid
        assert {p.book for p in h.engine.positions.values()} == {"TEST"}
        await h.option("131.00", "131.40")
        await h.index(24031, ist(10, 16, 10))  # 1.5R target on the index
        await h.engine.on_timer()

    asyncio.run(go())
    [(out, chk)] = outcomes(migrated_engine)
    assert out.startswith("TEST: OPENED"), out
    assert "shadow" not in chk and "mode" not in chk  # no shadow or portfolio book
    [t] = trades(migrated_engine)
    assert t.book == "TEST" and t.strategy_id == "test_pilot"
    with Session(migrated_engine) as s:
        assert s.scalar(select(RiskState).where(RiskState.book == "PAPER")) is None
        assert not [r for r in s.scalars(select(RiskState)) if r.book == "TEST" and r.trades]
        events = list(s.scalars(select(EventLog).where(EventLog.category == "TRADE")))
    from app.services.watchdog import Watchdog

    wd = Watchdog.__new__(Watchdog)
    wd.cfg = load_config()
    assert events and not any(wd._wanted(e) for e in events)  # quiet on Telegram


def test_the_pilot_is_never_gated_and_the_twin_leaves_it_out() -> None:
    from app.engine.gate import evaluate_all

    cfg = load_config()
    assert any(e.id == "test_pilot" for e in cfg.strategies)

    class NoDb:  # evaluate_all must skip the pilot before touching the database
        pass

    only = cfg.model_copy(update={"strategies": (StrategyEntry(id="test_pilot", active=True),)})
    assert evaluate_all(NoDb(), only, ist(16, 0)) == []  # type: ignore[arg-type]
