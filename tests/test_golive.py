"""Go-live (D149): the real book's own limits, the total-loss stop and the golive tool."""

from __future__ import annotations

import asyncio
import datetime as dt
from collections import Counter
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import Engine, select, update
from sqlalchemy.orm import Session

from app.brokers.paper import Depth, PaperBroker, PaperConfig
from app.config.loader import load_config
from app.config.schema import (
    InstanceConfig,
    LossLimit,
    ModesConfig,
    PlatformConfig,
    RiskConfig,
    StrategyEntry,
)
from app.core.types import InstanceRole, Mode
from app.db.models import StrategyRow
from app.db.seed import sync_strategies_table
from app.engine.risk import Breakers
from app.tools import golive
from tests.engine_harness import OPT, Clock, Harness, activate, ist, smap

D = Decimal
REPO = __import__("pathlib").Path(__file__).resolve().parents[1]
SIG = ("LONG_CE", 24000, 23985, 24030)
WIDE = LossLimit(pct_of_capital=100)


def real_risk(**kw: object) -> RiskConfig:
    base: dict[str, object] = {
        "capital_inr": D("50000"),
        "daily_loss": WIDE,
        "weekly_loss": WIDE,
        "monthly_loss": WIDE,
        "max_total_loss_inr": D("10000"),
        "max_trades_per_day": 4,
        "max_consecutive_losses": 99,
        "risk_per_trade_inr": D("4000"),
        "max_concurrent_positions": 2,
        "positions_per_underlying": "one_per_strategy",
        "max_premium_pct_of_capital": 60,
        "strategy_capital_pct": 40,
    }
    return RiskConfig.model_validate(base | kw)


# ---------------------------------------------------------------- total stop
def test_total_stop_spans_months_and_needs_a_typed_reset(migrated_engine: Engine) -> None:
    b = Breakers(migrated_engine, real_risk(), "REAL", "AWS1")
    days = [dt.date(2026, 11, 20), dt.date(2026, 12, 3), dt.date(2027, 1, 5)]
    for d in days[:2]:
        b.record_close(ist(11, 0, d=d), D("-4000"))
    assert not b.check(ist(11, 1, d=days[1])).tripped  # -8,000: still allowed
    st = b.check(ist(11, 1, d=days[1]), unrealized=D("-2500"))  # open loss counts too
    assert st.tripped and "total loss" in st.reasons[0]
    later = ist(10, 0, d=days[2])  # next month, after a restart: still stopped
    assert Breakers(migrated_engine, real_risk(), "REAL", "AWS1").check(later).tripped
    assert b.reset(later, Breakers.reset_phrase(later), "trader")
    assert not b.check(later).tripped  # a fresh ₹10,000 after the review
    b.record_close(later, D("-9000"))
    assert not b.check(later).tripped


def test_paper_books_have_no_total_stop(migrated_engine: Engine) -> None:
    b = Breakers(migrated_engine, real_risk(max_total_loss_inr=None), "PAPER", "AWS1")
    for m in (10, 11, 12):
        b.record_close(ist(11, 0, d=dt.date(2026, m, 2)), D("-9000"))
    assert not b.check(ist(11, 1, d=dt.date(2026, 12, 2))).tripped


# ---------------------------------------------------------------- engine
def live_harness(db: Engine, tmp: Path, risk_real: RiskConfig) -> tuple[Harness, PaperBroker]:
    cfg = PlatformConfig(
        strategies=(StrategyEntry(id="pdh_pdl_breakout", active=True),),
        instance=InstanceConfig(
            instance_role=InstanceRole.EXECUTION, registered_static_ip="13.200.1.1"
        ),
        modes=ModesConfig(global_ceiling=Mode.LIVE, live_strategies=("pdh_pdl_breakout",)),
        risk_real=risk_real,
    )
    activate(db)
    with Session(db) as s:
        s.execute(
            update(StrategyRow)
            .where(StrategyRow.id == "pdh_pdl_breakout")
            .values(requested_mode="LIVE", gate_status="overridden")
        )
        s.commit()
    clock = Clock(ist(9, 59))
    live = PaperBroker({OPT: smap().info(OPT)}, clock, PaperConfig(latency_s=0.0))
    h = Harness(db, tmp, clock=clock, cfg=cfg, live=live)
    h.health.static_ip_ok = h.health.exec_login = True
    code = h.engine.arming.request(clock(), "test")
    assert h.engine.arming.confirm(clock(), code, "test", {})
    h.strategy.script[ist(10, 0).astimezone(dt.UTC)] = SIG
    return h, live


def run_one(h: Harness, live: PaperBroker) -> str:
    async def go() -> None:
        live.on_market(OPT, Depth(D("120.00"), D("120.50"), 650, 650, D("120.2"), h.clock()))
        await h.minute(10, 0, 24000)

    asyncio.run(go())
    return str(h.engine.state.decisions[-1].outcome)


def test_real_book_opens_with_its_own_limits(migrated_engine: Engine, tmp_path: Path) -> None:
    h, live = live_harness(migrated_engine, tmp_path, real_risk())
    assert run_one(h, live) == "OPENED REAL LIVE"
    assert h.engine._breakers("REAL").cfg.capital_inr == D("50000")
    assert h.engine._breakers("PAPER").cfg is h.cfg.risk


def test_real_book_sizing_can_refuse_what_paper_allows(
    migrated_engine: Engine, tmp_path: Path
) -> None:
    # ₹5,000 x 60% = ₹3,000 of premium: one lot at 120.50 is far more
    h, live = live_harness(migrated_engine, tmp_path, real_risk(capital_inr=D("5000")))
    out = run_one(h, live)
    assert out.startswith("BLOCKED: real book:")
    assert not [p for p in h.engine.positions.values() if p.book == "REAL"]


# ---------------------------------------------------------------- config
def test_default_config_goes_live_with_four_strategies_and_a_small_book() -> None:
    cfg = load_config()
    assert cfg.modes.global_ceiling is Mode.LIVE
    assert set(cfg.modes.live_strategies) == {
        "chain_score_ce",
        "chain_skew_cwrite_ce",
        "ema200_reversal_1m_avg3",
        "supertrend_7_3_15m",
    }
    r = cfg.risk_for("REAL")
    assert (r.capital_inr, r.max_lots, r.max_total_loss_inr) == (D("50000"), 1, D("10000"))
    assert cfg.risk_for("PAPER").capital_inr == D("200000")


def test_unknown_live_strategy_is_refused() -> None:
    with pytest.raises(ValueError, match="live_strategies"):
        PlatformConfig(modes=ModesConfig(live_strategies=("nope",)))


# ---------------------------------------------------------------- golive tool
EVENING = dt.datetime(2026, 12, 17, 19, 0, tzinfo=dt.UTC)  # 00:30 IST next day


def seeded(db: Engine) -> None:
    with Session(db) as s:
        sync_strategies_table(s, EVENING)
        s.commit()


def test_enable_overrides_each_gate_with_the_typed_phrase(migrated_engine: Engine) -> None:
    from app.engine.gate import override_phrase

    cfg = load_config()
    seeded(migrated_engine)
    first = cfg.modes.live_strategies[0]

    def ask(prompt: str) -> str:  # the trader skips the first one
        sid = next(s for s in cfg.modes.live_strategies if s in prompt)
        return "" if sid == first else override_phrase(sid, EVENING)

    said: list[str] = []
    assert golive.enable(cfg, migrated_engine, EVENING, ask, said.append) == 1
    with Session(migrated_engine) as s:
        rows = {r.id: r for r in s.scalars(select(StrategyRow))}
    assert rows[first].requested_mode == "PAPER" and rows[first].gate_status == "not_run"
    for sid in cfg.modes.live_strategies[1:]:
        r = rows[sid]
        assert (r.active, r.requested_mode, r.gate_status) == (True, "LIVE", "overridden")
    lines, bad = golive.checklist(cfg, migrated_engine)
    assert any(first in ln and "requests PAPER" in ln for ln in lines)
    assert "this host is not the execution host" in bad  # the test config is a laptop
    golive.disable(cfg, migrated_engine, EVENING, said.append)
    with Session(migrated_engine) as s:
        assert not s.scalars(select(StrategyRow).where(StrategyRow.requested_mode != "PAPER")).all()


def test_enable_refuses_in_market_hours(migrated_engine: Engine) -> None:
    seeded(migrated_engine)
    said: list[str] = []
    rc = golive.enable(load_config(), migrated_engine, ist(11, 0), lambda _p: "", said.append)
    assert rc == 1 and "market hours" in said[0]


def test_a_strategy_outside_the_live_list_stays_paper(
    migrated_engine: Engine, tmp_path: Path
) -> None:
    h, live = live_harness(migrated_engine, tmp_path, real_risk())
    h.engine.cfg = h.cfg.model_copy(
        update={"modes": ModesConfig(global_ceiling=Mode.LIVE, live_strategies=("other",))}
    )
    assert run_one(h, live) == "OPENED PAPER PAPER"
    slot = h.engine.slots[0]
    _mode, why = h.engine._mode_for(slot, h.engine._row(slot.id), track=False)
    assert "not in modes.live_strategies" in why


def test_an_empty_live_list_allows_no_real_money(migrated_engine: Engine, tmp_path: Path) -> None:
    h, live = live_harness(migrated_engine, tmp_path, real_risk())
    h.engine.cfg = h.cfg.model_copy(update={"modes": ModesConfig(global_ceiling=Mode.LIVE)})
    assert run_one(h, live) == "OPENED PAPER PAPER"


def _sides(h: Harness, sides: tuple[str, ...]) -> None:
    h.engine.cfg = h.cfg.model_copy(
        update={
            "modes": ModesConfig(
                global_ceiling=Mode.LIVE,
                live_strategies=("pdh_pdl_breakout",),
                live_sides={"pdh_pdl_breakout": sides},  # type: ignore[dict-item]
            )
        }
    )


def test_a_side_outside_live_sides_trades_on_paper(migrated_engine: Engine, tmp_path: Path) -> None:
    h, live = live_harness(migrated_engine, tmp_path, real_risk())
    other = "PE" if SIG[0] == "LONG_CE" else "CE"
    _sides(h, (other,))
    assert run_one(h, live) == "OPENED PAPER PAPER"
    slot = h.engine.slots[0]
    _m, why = h.engine._mode_for(slot, h.engine._row(slot.id), track=False, direction=SIG[0])
    assert any("paper only (modes.live_sides)" in w for w in why)


def test_a_listed_side_still_trades_real(migrated_engine: Engine, tmp_path: Path) -> None:
    h, live = live_harness(migrated_engine, tmp_path, real_risk())
    _sides(h, (SIG[0].removeprefix("LONG_"),))
    assert run_one(h, live) == "OPENED REAL LIVE"


def test_default_config_live_calls_only_for_two_strategies() -> None:
    cfg = load_config()
    assert cfg.modes.live_sides == {
        "ema200_reversal_1m_avg3": ("CE",),
        "supertrend_7_3_15m": ("CE",),
    }


def test_live_sides_must_name_a_configured_strategy() -> None:
    with pytest.raises(ValueError, match="live_sides"):
        PlatformConfig(modes=ModesConfig(live_sides={"nope": ("CE",)}))


def test_a_paper_only_side_does_not_stop_live_trading(
    migrated_engine: Engine, tmp_path: Path
) -> None:
    # Codex on PR #113: the side downgrade must not latch live_lost
    h, live = live_harness(migrated_engine, tmp_path, real_risk())
    other = "PE" if SIG[0] == "LONG_CE" else "CE"
    _sides(h, (SIG[0].removeprefix("LONG_"),))
    slot = h.engine.slots[0]
    row = h.engine._row(slot.id)
    assert h.engine._mode_for(slot, row, direction=SIG[0])[0] is Mode.LIVE
    mode, _why = h.engine._mode_for(slot, row, direction=f"LONG_{other}")
    assert mode is Mode.PAPER and not slot.live_lost
    assert h.engine._mode_for(slot, row, direction=SIG[0])[0] is Mode.LIVE
    assert run_one(h, live) == "OPENED REAL LIVE"


def test_enable_works_in_a_fresh_process(migrated_engine: Engine) -> None:
    """`sudo algo-tool golive --enable` runs in a new process that never imported the
    plugins; every strategy was refused as "placeholder: no code yet"."""
    import subprocess
    import sys

    seeded(migrated_engine)
    code = (
        "import datetime as dt, os, sys\n"
        "from app.config.loader import load_config\n"
        "from app.db.session import make_engine\n"
        "from app.engine.gate import override_phrase\n"
        "from app.tools import golive\n"
        "assert 'app.strategies.plugins' not in sys.modules\n"
        "now = dt.datetime(2026, 12, 21, 12, 30, tzinfo=dt.UTC)\n"
        "cfg = load_config()\n"
        "e = make_engine(os.environ['ALGO_DB_URL'])\n"
        "ids = cfg.modes.live_strategies\n"
        "ask = lambda p: override_phrase(next(s for s in ids if s in p), now)\n"
        "said = []\n"
        "rc = golive.enable(cfg, e, now, ask, said.append)\n"
        "assert rc == 0, said\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True, cwd=REPO)  # noqa: S603
    with Session(migrated_engine) as s:
        rows = {r.id: r for r in s.scalars(select(StrategyRow))}
    for sid in load_config().modes.live_strategies:
        assert (rows[sid].active, rows[sid].requested_mode) == (True, "LIVE")


def test_real_orders_record_their_timing(migrated_engine: Engine, tmp_path: Path) -> None:
    # D160: the broker's answer time is stored with each sent order and read back by the
    # journal; a fill gives "fill seen after"
    from app.db.models import Order, OrderEvent
    from app.engine import trade_journal as tj

    h, live = live_harness(migrated_engine, tmp_path, real_risk())
    assert run_one(h, live) == "OPENED REAL LIVE"
    with Session(migrated_engine) as s:
        sent = [
            e
            for e in s.scalars(select(OrderEvent).where(OrderEvent.to_status == "SENT"))
            if isinstance(e.raw, dict)
        ]
        assert sent and all({"api_ms", "wait_ms"} <= set(e.raw) for e in sent)
        assert all(e.reason.startswith("accepted by broker in ") for e in sent)
        uid = s.scalars(select(Order.position_uid).where(Order.book == "REAL")).first()
        assert uid is not None
        t = tj._order_timing(s, [uid])[(uid, "entry")]
    assert t.api_ms is not None and t.api_ms >= 0 and t.reprices == 0


def test_journal_shows_order_timing() -> None:
    from app.engine import trade_journal as tj

    now = dt.datetime(2026, 12, 22, 5, 0, tzinfo=dt.UTC)
    row = tj.Row(
        "#A1",
        "s",
        "REAL",
        "BUY CALL",
        "NIFTY",
        65,
        now,
        now,
        D("100"),
        D("110"),
        D("100.3"),
        D("100"),
        None,
        D("110"),
        "target",
        D("600"),
        D("650"),
        D("50"),
        entry_timing=tj.Timing(api_ms=42, wait_ms=0, fill_s=1.3, reprices=1),
        exit_timing=tj.Timing(api_ms=60, wait_ms=0, fill_s=0.9),
    )
    paper = tj.Row(**{**row.__dict__, "book": "PAPER"})
    tm = tj.timing_summary([row, paper])
    assert tm is not None and tm["orders"] == 2 and tm["api_ms"] == 51 and tm["repriced"] == 1
    md = tj.markdown(now.date(), [row], Counter())
    assert "## Order timing" in md and "42 ms | 1.3 s | 1" in md
    text = tj.telegram_text(now.date(), [row], Counter())
    assert "Real orders (2): broker answered in 51 ms" in text
    assert tj.timing_summary([paper]) is None  # paper only: no real-order line


def test_only_price_changes_count_as_reprices(migrated_engine: Engine) -> None:
    # Codex on PR #121: a quantity-only modify (resize after a partial fill) is no reprice
    from app.db.models import Order, OrderEvent, Position
    from app.engine import trade_journal as tj

    t0 = dt.datetime(2026, 12, 22, 4, 0, tzinfo=dt.UTC)
    with Session(migrated_engine) as s:
        s.add(
            Position(
                position_uid="P1",
                instance_id="LAP1",
                book="REAL",
                mode="LIVE",
                broker="flattrade",
                strategy_id="s",
                instrument_key="OPT|NIFTY|2026-12-29|26000|CE",
                product="MIS",
                state="OPEN",
                qty_open=65,
                opened_at=t0,
            )
        )
        s.flush()  # the position first: orders point at it
        s.add(
            Order(
                client_tag="T1",
                instance_id="LAP1",
                position_uid="P1",
                book="REAL",
                mode="LIVE",
                broker="flattrade",
                purpose="ENTRY",
                instrument_key="OPT|NIFTY|2026-12-29|26000|CE",
                side="BUY",
                order_type="LMT",
                product="MIS",
                qty=65,
                limit_price=D("100.30"),
                status="FILLED",
                filled_qty=65,
                created_at=t0,
                updated_at=t0,
            )
        )
        s.flush()
        for raw in (
            {"limit": "100.60", "trigger": None, "qty": None},  # reprice
            {"limit": "100.60", "trigger": None, "qty": 65},  # same price: no
            {"limit": None, "trigger": None, "qty": 30},  # quantity only: no
            {"limit": "100.90", "trigger": None, "qty": None},  # reprice
        ):
            s.add(
                OrderEvent(
                    client_tag="T1",
                    at=t0,
                    from_status="ACKED",
                    to_status="ACKED",
                    reason="modify requested",
                    raw=raw,
                )
            )
        s.commit()
        t = tj._order_timing(s, ["P1"])[("P1", "entry")]
    assert t.reprices == 2
