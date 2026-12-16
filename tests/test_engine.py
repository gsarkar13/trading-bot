"""Engine end to end on paper: signal -> checks -> order -> exit -> ledger (Phase 2)."""

from __future__ import annotations

import asyncio
import datetime as dt
from pathlib import Path

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from app.config.schema import PlatformConfig, StrategyEntry
from app.core.types import PositionState
from app.db.models import RiskState, SignalRow, Trade
from tests.engine_harness import OPT, Harness, activate, ist


def outcomes(db: Engine) -> list[tuple[str, dict[str, object]]]:
    with Session(db) as s:
        return [
            (r.outcome, r.checklist) for r in s.scalars(select(SignalRow).order_by(SignalRow.id))
        ]


def trades(db: Engine) -> list[Trade]:
    with Session(db) as s:
        return list(s.scalars(select(Trade)))


def test_signal_to_closed_trade_in_shadow_and_portfolio_books(
    migrated_engine: Engine, tmp_path: Path
) -> None:
    activate(migrated_engine)
    h = Harness(migrated_engine, tmp_path)
    h.strategy.script[ist(10, 0).astimezone(dt.UTC)] = ("LONG_CE", 24000, 23985, 24030)

    async def go() -> None:
        await h.minute(10, 0, 24000)
        [(out, chk)] = outcomes(migrated_engine)
        assert out == "OPENED PAPER PAPER", out
        assert chk["shadow"] == "OPENED" and chk["lots"] == 1
        assert chk["contract"] == OPT.canonical
        ps = list(h.engine.positions.values())
        assert {p.book for p in ps} == {"SHADOW:pdh_pdl_breakout", "PAPER"}
        assert all(p.machine.state is PositionState.OPEN_PROTECTED for p in ps)
        await h.option("131.00", "131.40")
        await h.index(24031, ist(10, 1, 10))  # target on the index
        await h.engine.on_timer()

    asyncio.run(go())
    assert not h.engine.positions
    ts = trades(migrated_engine)
    assert len(ts) == 2 and {t.book for t in ts} == {"SHADOW:pdh_pdl_breakout", "PAPER"}
    for t in ts:
        assert t.entry_price == 120.5 and t.exit_price == 131.0 and t.qty == 65
        assert t.net_pnl < t.gross_pnl
    assert len(h.strategy.opened) == 1
    with Session(migrated_engine) as s:
        day = s.scalar(
            select(RiskState).where(RiskState.book == "PAPER", RiskState.period == "day")
        )
        assert day is not None and day.trades == 1 and day.realized_pnl == ts[0].net_pnl


def test_entries_blocked_by_time_guard_research_only_and_stale_data(
    migrated_engine: Engine, tmp_path: Path
) -> None:
    activate(migrated_engine)
    h = Harness(migrated_engine, tmp_path)
    for t in (ist(9, 20), ist(10, 5), ist(10, 10)):
        h.strategy.script[t.astimezone(dt.UTC)] = ("LONG_CE", 24000, 23985, 24030)

    async def go() -> None:
        h.at(ist(9, 19))
        await h.minute(9, 20, 24000)
        await h.minute(10, 5, 52000, u="BANKNIFTY")
        h.strategy.script[ist(10, 5).astimezone(dt.UTC)] = ("LONG_CE", 24000, 23985, 24030)
        await h.index(24000, ist(10, 10, 0))
        await h.index(24000, ist(10, 10, 50))
        h.at(ist(10, 11, 9))  # closed late by the timer: last tick 19 s old
        await h.engine.on_timer()

    asyncio.run(go())
    outs = [o for o, _ in outcomes(migrated_engine)]
    assert "no entries 09:15-09:30" in outs[0]
    assert "research-only" in outs[1]
    assert "stale ticks" in outs[2]
    assert not h.engine.positions


def _no_cooldown() -> PlatformConfig:
    cfg = PlatformConfig(strategies=(StrategyEntry(id="pdh_pdl_breakout", active=True),))
    return cfg.model_copy(
        update={"risk": cfg.risk.model_copy(update={"cooldown_minutes_after_exit": 0})}
    )


def test_flatten_all_exits_and_stops_new_entries(migrated_engine: Engine, tmp_path: Path) -> None:
    activate(migrated_engine)
    h = Harness(migrated_engine, tmp_path, cfg=_no_cooldown())
    h.strategy.script[ist(10, 0).astimezone(dt.UTC)] = ("LONG_CE", 24000, 23985, 24030)
    h.strategy.script[ist(10, 1).astimezone(dt.UTC)] = ("LONG_CE", 24000, 23985, 24030)

    async def go() -> None:
        await h.minute(10, 0, 24000)
        assert len(h.engine.positions) == 2
        await h.option("119.00", "119.40")
        n = await h.engine.flatten_all("test", "dashboard")
        assert n == 2
        await h.engine.on_timer()
        assert not h.engine.positions
        await h.minute(10, 1, 24000)

    asyncio.run(go())
    out, chk = outcomes(migrated_engine)[-1]
    assert out.startswith("BLOCKED: entries halted"), out
    assert chk["shadow"] == "OPENED"  # the virtual shadow book keeps its own record
    assert len(trades(migrated_engine)) == 2


def test_shadow_book_waits_out_the_cooldown_like_the_backtest(
    migrated_engine: Engine, tmp_path: Path
) -> None:
    """D88 (twin test): the shadow book applies the backtest's per-book cooldown, so the
    gate measures the rule that was backtested, not extra re-entries."""
    activate(migrated_engine)
    h = Harness(migrated_engine, tmp_path)  # default 10-minute cooldown
    h.strategy.script[ist(10, 0).astimezone(dt.UTC)] = ("LONG_CE", 24000, 23985, 24030)
    h.strategy.script[ist(10, 1).astimezone(dt.UTC)] = ("LONG_CE", 24000, 23985, 24030)

    async def go() -> None:
        await h.minute(10, 0, 24000)
        await h.option("119.00", "119.40")
        await h.engine.flatten_all("test", "dashboard")
        await h.engine.on_timer()
        await h.minute(10, 1, 24000)

    asyncio.run(go())
    _, chk = outcomes(migrated_engine)[-1]
    assert chk["shadow"] == "COOLDOWN"


def test_square_off_at_1510(migrated_engine: Engine, tmp_path: Path) -> None:
    activate(migrated_engine)
    h = Harness(migrated_engine, tmp_path)
    h.strategy.script[ist(14, 40).astimezone(dt.UTC)] = ("LONG_CE", 24000, 23985, 24100)

    async def go() -> None:
        await h.minute(14, 40, 24000)
        assert len(h.engine.positions) == 2
        await h.option("121.00", "121.40")
        h.at(ist(15, 10, 0))
        await h.engine.on_timer()
        assert not h.engine.positions

    asyncio.run(go())
    assert len(trades(migrated_engine)) == 2


def test_lower_priority_is_superseded_but_its_shadow_book_trades(
    migrated_engine: Engine, tmp_path: Path
) -> None:
    activate(migrated_engine)
    h = Harness(migrated_engine, tmp_path)
    h.strategy.script[ist(10, 0).astimezone(dt.UTC)] = ("LONG_CE", 24000, 23985, 24030)
    h.strategy.script[ist(10, 1).astimezone(dt.UTC)] = ("LONG_CE", 24000, 23985, 24030)

    async def go() -> None:
        await h.minute(10, 0, 24000)
        await h.minute(10, 1, 24000)

    asyncio.run(go())
    outs = outcomes(migrated_engine)
    assert outs[1][0] == "BLOCKED: position open"
    assert outs[1][1]["shadow"] == "POSITION_OPEN"


def test_journal_summarises_the_day(migrated_engine: Engine, tmp_path: Path) -> None:
    from app.engine.journal import write_journal

    test_signal_to_closed_trade_in_shadow_and_portfolio_books(migrated_engine, tmp_path)
    stats = write_journal(migrated_engine, dt.date(2026, 12, 2), notes="followed the plan")
    books = stats["books"]
    assert isinstance(books, dict) and books["PAPER"]["trades"] == 1
    assert books["PAPER"]["wins"] == 1 and stats["signals"] == 1
    again = write_journal(migrated_engine, dt.date(2026, 12, 2))  # idempotent
    assert again["books"] == books


def test_warmup_views_match_the_backtest_views(migrated_engine: Engine) -> None:
    from app.config.schema import PlatformConfig
    from app.data.store import upsert_bars
    from app.engine.history import DbHistory, warmup_views
    from tests.helpers import session_bars

    days = [dt.date(2026, 11, 30), dt.date(2026, 12, 1)]
    for i, d in enumerate(days):
        upsert_bars(
            migrated_engine,
            "INDEX|NIFTY",
            "1m",
            "fyers_hist",
            session_bars(d, 24000 + i * 50, seed=i),
        )
    cfg = PlatformConfig()
    views, ds = warmup_views(cfg, migrated_engine, ["NIFTY"], dt.date(2026, 12, 2), 10)
    vs = views["NIFTY"]
    assert len(vs) == 750 and vs[0].new_session and vs[375].new_session
    assert vs[375].prior_day is not None  # day 2 sees day 1's daily candle
    h = DbHistory(cfg, migrated_engine, ds, dt.date(2026, 12, 2))
    pd = h.prior_day("NIFTY", dt.date(2026, 12, 2))
    assert pd is not None and pd.close == vs[-1].bar.close
    assert h.chain_at("NIFTY") is None and h.oi_pulse("NIFTY", vs[-1].now) is None


def test_paper_loss_streak_resets_next_morning_but_real_does_not(
    migrated_engine: Engine, tmp_path: Path
) -> None:
    """D92: yesterday's PAPER loss-streak stop is lifted when the engine starts the next
    day (as the backtest assumes); REAL always waits for the trader's own reset."""
    from decimal import Decimal

    from app.engine.risk import Breakers

    cfg = PlatformConfig(strategies=(StrategyEntry(id="pdh_pdl_breakout", active=True),))
    yday = ist(14, 0) - dt.timedelta(days=1)
    for book in ("PAPER", "REAL"):
        b = Breakers(migrated_engine, cfg.risk, book, "LAP1")
        for _ in range(cfg.risk.max_consecutive_losses):
            b.record_close(yday, Decimal(-100))
        assert b.check(yday).tripped
    h = Harness(migrated_engine, tmp_path, cfg=cfg)
    asyncio.run(h.engine.start())
    now = h.clock()
    assert not Breakers(migrated_engine, cfg.risk, "PAPER", "LAP1").check(now).tripped
    assert Breakers(migrated_engine, cfg.risk, "REAL", "LAP1").check(now).tripped
    assert any("reset automatically" in a.message for a in h.alerts.recent)
    asyncio.run(h.engine.start())  # a restart the same day changes nothing more
    assert sum("reset automatically" in a.message for a in h.alerts.recent) == 1


def test_trade_messages_name_strategy_trade_number_prices_and_reason(
    migrated_engine: Engine, tmp_path: Path
) -> None:
    # D111: one "opened" message on the fill with the option price, stop and target; one
    # "closed" message naming the strategy, the trade number and why it closed
    from app.engine.engine import contract_label, trade_ref

    activate(migrated_engine)
    h = Harness(migrated_engine, tmp_path)
    h.strategy.script[ist(10, 0).astimezone(dt.UTC)] = ("LONG_CE", 24000, 23985, 24030)

    async def go() -> None:
        await h.minute(10, 0, 24000)
        await h.engine.on_timer()
        await h.option("131.00", "131.40")
        await h.index(24031, ist(10, 1, 10))
        await h.engine.on_timer()

    asyncio.run(go())
    msgs = [a for a in h.alerts.recent if a.category == "TRADE" and a.data.get("book") == "PAPER"]
    opened = [a for a in msgs if a.data["event"] == "opened"]
    closed = [a for a in msgs if a.data["event"] == "closed"]
    assert len(opened) == 1 and len(closed) == 1
    uid = opened[0].data["uid"]
    ref = f"#{trade_ref(str(uid))}"
    o, c = opened[0].message, closed[0].message
    assert "PAPER PAPER" not in o and "pdh_pdl_breakout" in o and ref in o
    assert "BUY CALL" in o and contract_label(OPT) in o and "filled ₹120.50" in o
    assert "stop 23985.00 · target 24030.00" in o and "Order ₹" in o and "(ask ₹120.50)" in o
    assert c.startswith("✅ CLOSED") and ref in c and "pdh_pdl_breakout" in c
    assert "Reason: target" in c and "₹120.50 → ₹131.00" in c and "Net +₹" in c
    assert "Exit order ₹" in c and "(bid ₹" in c and "filled ₹131.00" in c
    assert closed[0].data["uid"] == uid


def test_the_day_journal_lists_each_trade_with_order_fill_and_reason(
    migrated_engine: Engine, tmp_path: Path
) -> None:
    # D112: formatted journal, Telegram text and a Markdown file
    from app.engine.trade_journal import write_and_send

    activate(migrated_engine)
    h = Harness(migrated_engine, tmp_path)
    h.strategy.script[ist(10, 0).astimezone(dt.UTC)] = ("LONG_CE", 24000, 23985, 24030)

    async def go() -> None:
        await h.minute(10, 0, 24000)
        await h.engine.on_timer()
        await h.option("131.00", "131.40")
        await h.index(24031, ist(10, 1, 10))
        await h.engine.on_timer()

    asyncio.run(go())
    day = ist(10, 0).date()
    p = write_and_send(migrated_engine, day, h.alerts, tmp_path / "journal")
    md = p.read_text(encoding="utf-8")
    [msg] = [a for a in h.alerts.recent if a.category == "JOURNAL"]
    assert "📒 JOURNAL" in msg.message and "1 trade(s) · 1 won" in msg.message
    assert "pdh_pdl_breakout" in msg.message and "target" in msg.message
    assert "| # | Strategy |" in md and "| 120.50 |" in md and "| 131.00 |" in md
    assert "target" in md and "SHADOW" not in md  # the portfolio book only


def test_journal_splits_blocked_signals_by_reason() -> None:
    from app.engine.trade_journal import _reasons, _signal_line

    assert _reasons("OPENED PAPER PAPER") == ["traded"]
    assert _reasons("BLOCKED: strategy switched off") == ["strategy switched off"]
    assert _reasons("BLOCKED: max positions; cooldown after exit") == [
        "max positions",
        "cooldown after exit",
    ]
    assert _reasons("SUPERSEDED by pivot_r1s1_15m") == ["SUPERSEDED by pivot_r1s1_15m"]
    from collections import Counter

    line = _signal_line(
        Counter({("a", "traded"): 2, ("a", "strategy switched off"): 5, ("b", "position open"): 1})
    )
    assert "Signals not traded (6; traded 2)" in line and "• strategy switched off: 5" in line


def test_a_trailed_stop_applies_from_the_next_candle(
    migrated_engine: Engine, tmp_path: Path
) -> None:
    """Codex on PR #74: a stop moved on a candle's close must not be tested against that
    same candle's low (the backtester and the studies apply it from the next candle)."""
    activate(migrated_engine)
    h = Harness(migrated_engine, tmp_path)
    h.strategy.script[ist(10, 0).astimezone(dt.UTC)] = ("LONG_CE", 24000, 23985, None)

    async def go() -> None:
        await h.minute(10, 0, 24000)
        assert len(h.engine.positions) == 2
        await h.option("121.00", "121.40")
        h.strategy.exit_action, h.strategy.exit_stop = "TRAIL", 23999.0
        # 10:01 dips to 23995 (above the old stop), then the strategy trails to 23999
        await h.index(24010, ist(10, 1, 0))
        await h.index(23995, ist(10, 1, 20))
        await h.index(24005, ist(10, 1, 58))
        h.at(ist(10, 2, 2.5))
        await h.engine.on_timer()
        assert len(h.engine.positions) == 2  # not stopped by the candle it trailed on
        assert all(p.stop == 23999.0 for p in h.engine.positions.values())
        h.strategy.exit_action = "HOLD"
        await h.minute(10, 2, 23996)  # the next candle trades through the new stop
        assert not h.engine.positions or all(p.exit_sent for p in h.engine.positions.values())

    asyncio.run(go())


def test_todays_chain_read_uses_the_time_index(migrated_engine: Engine) -> None:
    """D146: with only (underlying, expiry) to go by, SQLite read every snapshot of the
    underlying ever recorded and sorted them, twice a minute (20 s stalls on the server)."""
    from sqlalchemy import text

    q = (
        "EXPLAIN QUERY PLAN SELECT snapshot_id, taken_at, expiry, spot, strike, option_type, "
        "oi, ltp FROM option_chain_snapshots WHERE underlying = :u AND taken_at >= :a "
        "AND taken_at < :b ORDER BY taken_at"
    )
    with migrated_engine.connect() as c:
        plan = " ".join(str(r[3]) for r in c.execute(text(q), {"u": "NIFTY", "a": "x", "b": "y"}))
    assert "ix_option_chain_snapshots_underlying_taken_at" in plan
    assert "TEMP B-TREE" not in plan  # no sort of the whole history


def test_oi_pulse_and_chain_strategies_share_one_read_a_minute(
    migrated_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.engine import history as hist

    calls: list[dt.date] = []

    def fake(engine: object, u: str, a: dt.date, b: dt.date, policy: str) -> list[object]:
        calls.append(a)
        return []

    monkeypatch.setattr(hist, "load_chain_points", fake)
    h = hist.DbHistory(PlatformConfig(), migrated_engine)
    t = ist(10, 0)
    h.oi_pulse("NIFTY", t)
    h.chain_series("NIFTY", t)  # the same minute: no second read
    assert len(calls) == 1
    h.oi_pulse("NIFTY", t + dt.timedelta(minutes=1))
    h.chain_series("NIFTY", t + dt.timedelta(minutes=1))
    assert len(calls) == 2  # one read per minute, not two
