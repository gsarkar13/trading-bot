import datetime as dt

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from app.db.models import StrategyHistory, StrategyRow
from app.db.seed import sync_strategies_table
from app.strategies import registry
from app.strategies.seed import SEED_ROWS
from tests.test_strategies_table import _Dummy

NOW = dt.datetime(2026, 11, 27, 4, 0, tzinfo=dt.UTC)
REPO = __import__("pathlib").Path(__file__).resolve().parents[1]


def test_seed_inserts_all_rows_once(migrated_engine: Engine) -> None:
    with Session(migrated_engine) as s:
        assert len(sync_strategies_table(s, NOW)) == len(SEED_ROWS) == 40  # D158
        s.commit()
        assert sync_strategies_table(s, NOW) == []  # idempotent
        rows = s.scalars(select(StrategyRow).order_by(StrategyRow.priority)).all()
        assert [r.priority for r in rows] == list(range(1, 41))
        assert all(r.requested_mode == "PAPER" for r in rows)
        # D110: the 11 paper strategies start ON, everything else (test pilot too) OFF
        on = {r.id for r in rows if r.active}
        assert (
            on == {r.id for r in SEED_ROWS if r.default_active} and len(on) == 22
        )  # D157 -1, D158 +1
        assert "test_pilot" not in on and "vol_engulf_15m" in on and "pivot_r1s1_15m" in on
        assert len(s.scalars(select(StrategyHistory)).all()) == 40


def test_untouched_paper_rows_switch_on_once_but_trader_choices_stay(
    migrated_engine: Engine,
) -> None:
    with Session(migrated_engine) as s:
        sync_strategies_table(s, NOW)
        s.commit()
        untouched = s.get(StrategyRow, "pivot_cpr_15m")
        switched_off = s.get(StrategyRow, "ema9_21_15m")
        assert untouched is not None and switched_off is not None
        untouched.active = False  # as an older build seeded it: off, version 1
        switched_off.active, switched_off.version = False, 3  # the trader turned it off
        s.commit()
        sync_strategies_table(s, NOW)
        s.commit()
        assert s.get(StrategyRow, "pivot_cpr_15m").active  # type: ignore[union-attr]
        assert not s.get(StrategyRow, "ema9_21_15m").active  # type: ignore[union-attr]
        sync_strategies_table(s, NOW)  # once only
        assert s.get(StrategyRow, "pivot_cpr_15m").version == 2  # type: ignore[union-attr]


def test_seed_keeps_trader_edits_and_refreshes_code_status(
    migrated_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(registry, "_REGISTRY", {})
    with Session(migrated_engine) as s:
        sync_strategies_table(s, NOW)
        row = s.get(StrategyRow, "pdh_pdl_breakout")
        assert row is not None and row.code_status == "placeholder"
        row.priority = 7  # trader re-ranked it
        s.commit()
        registry.register(_Dummy)  # plugin now exists
        sync_strategies_table(s, NOW)
        s.commit()
        row = s.get(StrategyRow, "pdh_pdl_breakout")
        assert row is not None and row.code_status == "implemented" and row.priority == 7


def test_update_sh_path_keeps_strategies_on(migrated_engine: Engine) -> None:
    """D110: `update.sh` runs init_db in a fresh process that never imported the plugins;
    that used to mark every strategy a placeholder and switch them all OFF."""
    import subprocess
    import sys

    with Session(migrated_engine) as s:
        sync_strategies_table(s, NOW)
        s.commit()
    code = (
        "import datetime as dt, os, sys\n"
        "from sqlalchemy.orm import Session\n"
        "from app.db.seed import sync_strategies_table\n"
        "from app.db.session import make_engine\n"
        "assert 'app.strategies.plugins' not in sys.modules\n"
        "e = make_engine(os.environ['ALGO_DB_URL'])\n"
        "with Session(e) as s:\n"
        "    sync_strategies_table(s, dt.datetime.now(dt.UTC)); s.commit()\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True, cwd=REPO)  # noqa: S603
    with Session(migrated_engine) as s:
        on = {r.id for r in s.scalars(select(StrategyRow)) if r.active}
        impl = {r.id for r in s.scalars(select(StrategyRow)) if r.code_status == "implemented"}
    assert len(on) == 22 and "pivot_r1s1_15m" in impl and "chain_skew_res_ce" in on


def test_a_dropped_strategy_is_switched_off_once(migrated_engine: Engine) -> None:
    # D157: vol_engulf_5m was on paper (active) before the seed dropped it
    with Session(migrated_engine) as s:
        sync_strategies_table(s, NOW)
        s.commit()
        row = s.get(StrategyRow, "vol_engulf_5m")
        assert row is not None and not row.active and row.stage == "dropped"
        row.active, row.stage = True, "paper"
        s.commit()
        sync_strategies_table(s, NOW)
        s.commit()
        assert not row.active and row.stage == "dropped"
        assert sync_strategies_table(s, NOW) == []


def test_a_dropped_strategy_already_off_gets_its_stage(migrated_engine: Engine) -> None:
    # Codex on PR #115: a row the trader had switched off kept stage "paper"
    with Session(migrated_engine) as s:
        sync_strategies_table(s, NOW)
        s.commit()
        row = s.get(StrategyRow, "vol_engulf_5m")
        assert row is not None
        row.active, row.stage = False, "paper"
        s.commit()
        sync_strategies_table(s, NOW)
        s.commit()
        assert not row.active and row.stage == "dropped"
        v = row.version
        sync_strategies_table(s, NOW)  # nothing left to change
        s.commit()
        assert row.version == v
