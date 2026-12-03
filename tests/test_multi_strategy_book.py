"""Portfolio book with several strategies on one underlying (D81).

`risk.positions_per_underlying: one_per_strategy` lets each strategy hold its own NIFTY
position in the PAPER book; max_concurrent_positions is still shared. The brief's
default ("one") keeps SUPERSEDED for a second strategy on the same underlying."""

from __future__ import annotations

import asyncio
import datetime as dt
from pathlib import Path
from typing import ClassVar

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from app.config.schema import PdhPdlParams, PlatformConfig, RiskConfig, StrategyEntry
from app.db.models import SignalRow
from app.engine.engine import Slot
from tests.engine_harness import Harness, ScriptedStrategy, activate, ist


class _Second(ScriptedStrategy):
    id: ClassVar[str] = "pivot_r1s1_15m"


def _run(db: Engine, tmp: Path, mode: str, max_pos: int) -> dict[str, str]:
    activate(db)
    activate(db, "pivot_r1s1_15m")
    cfg = PlatformConfig(
        risk=RiskConfig(
            positions_per_underlying=mode,  # type: ignore[arg-type]
            max_concurrent_positions=max_pos,
            max_trades_per_day=10,
        ),
        strategies=(
            StrategyEntry(id="pdh_pdl_breakout", active=True),
            StrategyEntry(id="pivot_r1s1_15m", active=True),
        ),
    )
    h = Harness(db, tmp, cfg=cfg)
    two = _Second(PdhPdlParams(), "hash-2")
    h.engine.slots.append(Slot("pivot_r1s1_15m", two, cfg.strategies[1], 0))
    at = ist(10, 0).astimezone(dt.UTC)
    h.strategy.script[at] = ("LONG_CE", 24000, 23985, 24030)
    two.script[at] = ("LONG_PE", 24000, 24015, 23970)

    async def go() -> None:
        await h.minute(10, 0, 24000)

    asyncio.run(go())
    with Session(db) as s:
        return {r.strategy_id: r.outcome for r in s.scalars(select(SignalRow))}


def test_one_position_per_underlying_by_default(migrated_engine: Engine, tmp_path: Path) -> None:
    out = _run(migrated_engine, tmp_path, "one", 6)
    assert out["pdh_pdl_breakout"] == "OPENED PAPER PAPER"
    assert out["pivot_r1s1_15m"].startswith("SUPERSEDED")


def test_each_strategy_its_own_position(migrated_engine: Engine, tmp_path: Path) -> None:
    out = _run(migrated_engine, tmp_path, "one_per_strategy", 6)
    assert out == {
        "pdh_pdl_breakout": "OPENED PAPER PAPER",
        "pivot_r1s1_15m": "OPENED PAPER PAPER",
    }


def test_shared_concurrent_limit_still_applies(migrated_engine: Engine, tmp_path: Path) -> None:
    out = _run(migrated_engine, tmp_path, "one_per_strategy", 1)
    assert out["pdh_pdl_breakout"] == "OPENED PAPER PAPER"
    assert out["pivot_r1s1_15m"] == "SUPERSEDED: max 1 concurrent position(s)"
