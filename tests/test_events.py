"""Big-event days (D95): no new entries in an event window."""

from __future__ import annotations

import asyncio
import datetime as dt
from pathlib import Path

import pytest
from sqlalchemy import Engine

from app.engine.events import EVENTS, Event, event_block, load_events
from tests.engine_harness import DAY, Harness, activate, ist
from tests.test_engine import outcomes


def test_file_loads_windows_and_all_day_events(tmp_path: Path) -> None:
    assert load_events(EVENTS)  # the committed calendar parses
    f = tmp_path / "e.yaml"
    f.write_text(
        "- {date: 2027-02-01, name: Budget}\n"
        "- {date: 2027-02-05, name: RBI, from: '09:30', to: '11:00'}\n"
        "- {date: 2027-02-08, name: Bare, from: 09:30, to: 11:00}\n",
        encoding="utf-8",
    )
    ev = load_events(f)
    budget = dt.datetime.combine(dt.date(2027, 2, 1), dt.time(14, 0), ist(9, 0).tzinfo)
    assert "Budget" in (event_block(budget, ev) or "")
    rbi = ev[1]
    on = dt.datetime.combine(rbi.date, dt.time(10, 0), ist(9, 0).tzinfo)
    off = dt.datetime.combine(rbi.date, dt.time(11, 0), ist(9, 0).tzinfo)
    assert rbi.covers(on) and not rbi.covers(off)
    assert ev[2].start == dt.time(9, 30)  # unquoted 09:30 (YAML minutes) is read right
    f.write_text("- {date: 2027-02-05, name: X, from: '09:30'}\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_events(f)


def test_engine_takes_no_new_entry_in_the_window(migrated_engine: Engine, tmp_path: Path) -> None:
    activate(migrated_engine)
    h = Harness(migrated_engine, tmp_path)
    h.engine.events = [Event(DAY, "RBI policy", dt.time(9, 30), dt.time(11, 0))]
    h.strategy.script[ist(10, 0).astimezone(dt.UTC)] = ("LONG_CE", 24000, 23985, 24030)

    asyncio.run(h.minute(10, 0, 24000))
    [(out, _)] = outcomes(migrated_engine)
    assert out.startswith("BLOCKED") and "event day: RBI policy (09:30-11:00)" in out
    assert not h.engine.positions


def test_strategy_capital_cap_blocks_the_portfolio_entry(
    migrated_engine: Engine, tmp_path: Path
) -> None:
    """D96: one strategy can't tie up more premium than its cap (shadow book unaffected)."""
    from app.config.schema import PlatformConfig, StrategyEntry

    cfg = PlatformConfig(
        strategies=(StrategyEntry(id="pdh_pdl_breakout", active=True, capital_pct=3),)
    )  # ₹50,000 x 3% = ₹1,500 < one lot at ~₹120 x 65
    activate(migrated_engine)
    h = Harness(migrated_engine, tmp_path, cfg=cfg)
    h.strategy.script[ist(10, 0).astimezone(dt.UTC)] = ("LONG_CE", 24000, 23985, 24030)
    asyncio.run(h.minute(10, 0, 24000))
    [(out, chk)] = outcomes(migrated_engine)
    assert "strategy capital cap" in out and chk["shadow"] == "OPENED"
    assert {p.book for p in h.engine.positions.values()} == {"SHADOW:pdh_pdl_breakout"}
