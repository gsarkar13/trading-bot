"""Phase 3 gate (section 21): pass, each failure, baseline comparison, override."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from pathlib import Path

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from app.config.schema import PlatformConfig, StrategyEntry
from app.db.models import EventLog, Position, StrategyGateReport, StrategyRow, Trade
from app.engine.gate import evaluate, override, override_phrase, record
from tests.engine_harness import activate

D = Decimal
NOW = dt.datetime(2026, 12, 31, 12, 0, tzinfo=dt.UTC)
S1 = "ema200_hammer_rvol_oi"
CFG = PlatformConfig(strategies=(StrategyEntry(id=S1), StrategyEntry(id="pdh_pdl_breakout")))


def trades(db: Engine, sid: str, n: int, nets: list[str], days: int = 35) -> None:
    with Session(db) as s:
        for i in range(n):
            at = NOW - dt.timedelta(days=days) + dt.timedelta(hours=i * days * 24 / n)
            net = D(nets[i % len(nets)])
            s.add(
                Position(
                    position_uid=f"{sid[:6]}{i:04d}",
                    instance_id="LAP1",
                    book=f"SHADOW:{sid}",
                    mode="PAPER",
                    broker="paper",
                    strategy_id=sid,
                    instrument_key="OPT|NIFTY|2026-12-08|24000|CE",
                    product="MIS",
                    state="CLOSED",
                    qty_open=0,
                    self_reported=False,
                )
            )
            s.flush()
            s.add(
                Trade(
                    position_uid=f"{sid[:6]}{i:04d}",
                    strategy_id=sid,
                    book=f"SHADOW:{sid}",
                    instrument_key="OPT|NIFTY|2026-12-08|24000|CE",
                    entry_at=at,
                    exit_at=at + dt.timedelta(minutes=20),
                    qty=65,
                    entry_price=D(100),
                    exit_price=D(100),
                    gross_pnl=net + 20,
                    charges={},
                    charges_total=D(20),
                    net_pnl=net,
                    compliance_score=100,
                    overrides=[],
                    self_reported=False,
                    charges_table_version="t",
                    config_hash="h",
                )
            )
        s.commit()


def test_passes_with_enough_good_trades_that_beat_the_baseline(migrated_engine: Engine) -> None:
    activate(migrated_engine)
    trades(migrated_engine, S1, 45, ["300", "-200"])  # +50 a trade
    trades(migrated_engine, "pdh_pdl_breakout", 45, ["200", "-200"])  # 0 a trade
    r = evaluate(migrated_engine, CFG, S1, NOW)
    assert r.passed, r.failures
    record(migrated_engine, CFG, r, NOW, "LAP1")
    with Session(migrated_engine) as s:
        row = s.get(StrategyRow, S1)
        assert row is not None and row.gate_status == "passed" and row.gate_passed_on
        assert s.scalar(select(StrategyGateReport.passed)) is True


def test_each_rule_can_fail(migrated_engine: Engine) -> None:
    activate(migrated_engine)
    trades(migrated_engine, S1, 30, ["300", "-200"], days=20)
    r = evaluate(migrated_engine, CFG, S1, NOW)
    assert any("paper trades < 40" in f for f in r.failures)
    assert any("weeks < 4" in f for f in r.failures)


def test_must_beat_the_baseline_and_have_no_invariant_breaks(migrated_engine: Engine) -> None:
    activate(migrated_engine)
    trades(migrated_engine, S1, 45, ["300", "-200"])  # +50
    trades(migrated_engine, "pdh_pdl_breakout", 45, ["400", "-200"])  # +100
    r = evaluate(migrated_engine, CFG, S1, NOW)
    assert "does not beat the PDH/PDL baseline over the same period" in r.failures
    with Session(migrated_engine) as s:
        s.add(
            EventLog(
                at=NOW - dt.timedelta(days=3),
                category="ORDER",
                severity="critical",
                instance_id="LAP1",
                message="P1: INVARIANT two working exit-side orders",
                data={},
            )
        )
        s.commit()
    r2 = evaluate(migrated_engine, CFG, "pdh_pdl_breakout", NOW)
    assert r2.failures == ["1 invariant violation(s)"]  # the baseline itself isn't compared


def test_override_needs_the_phrase_and_is_a_rule_violation(
    migrated_engine: Engine, tmp_path: Path
) -> None:
    activate(migrated_engine)
    assert not override(migrated_engine, S1, "yes", "test", NOW, "LAP1")
    assert override(migrated_engine, S1, override_phrase(S1, NOW), "test", NOW, "LAP1")
    trades(migrated_engine, S1, 5, ["-100"])
    record(migrated_engine, CFG, evaluate(migrated_engine, CFG, S1, NOW), NOW, "LAP1")
    with Session(migrated_engine) as s:
        row = s.get(StrategyRow, S1)
        assert row is not None and row.gate_status == "overridden"  # stays until it passes
        assert (
            s.scalar(
                select(EventLog.id).where(EventLog.message.contains("RULE VIOLATION: gate for"))
            )
            is not None
        )


def test_no_baseline_trades_is_not_a_pass(migrated_engine: Engine) -> None:
    activate(migrated_engine)
    trades(migrated_engine, S1, 45, ["300", "-200"])
    r = evaluate(migrated_engine, CFG, S1, NOW)
    assert "no PDH/PDL baseline trades over the same period to compare" in r.failures
