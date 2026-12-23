"""D165: the engine's warm-up data is released, and only traded underlyings reach the
strategies."""

from __future__ import annotations

import asyncio
import datetime as dt
from pathlib import Path
from typing import Any

from sqlalchemy import Engine

from app.config.loader import load_config
from app.core.timeutil import IST
from app.data.bars import Bar
from app.engine.history import release_memory, slim_after_warmup
from app.research.dataset import Dataset, UnderlyingData
from app.services.engine_service import EngineService
from app.strategies.base import MarketView
from app.strategies.oi import ChainPoint
from tests.engine_harness import Harness, activate, ist, smap
from tests.test_engine_service import FakeRecorder


def _bar(d: dt.date, px: float) -> Bar:
    return Bar(dt.datetime.combine(d, dt.time(9, 15), IST), px, px, px, px, 1.0)


def test_slim_keeps_what_the_live_engine_reads() -> None:
    d1, d2, d3 = dt.date(2026, 12, 21), dt.date(2026, 12, 22), dt.date(2026, 12, 23)
    pt = ChainPoint(dt.datetime.combine(d2, dt.time(10), IST), 24000.0, {24000.0: 1}, {})
    ud = UnderlyingData(
        "NIFTY",
        bars=[_bar(d1, 1.0), _bar(d2, 2.0)],
        futures={_bar(d2, 2.0).ts: _bar(d2, 2.0)},
        daily={d1: _bar(d1, 10.0), d2: _bar(d2, 20.0)},
        trading_days=[d1, d2],
        chain_points=[pt] * 1000,
    )
    ds = Dataset({"NIFTY": ud}, [_bar(d2, 15.0)], {d1: _bar(d1, 14.0)}, {"k": {}}, {})
    before = (ud.prior_day(d3), ds.vix_prior_close(d3))
    slim_after_warmup(ds)
    release_memory()
    assert (ud.prior_day(d3), ds.vix_prior_close(d3)) == before
    assert before[0] is not None and before[0].close == 20.0 and before[1] == 15.0
    assert not ud.bars and not ud.futures and not ud.chain_points and not ds.option_bars


def test_untraded_underlying_never_reaches_the_strategies(
    tmp_path: Path, migrated_engine: Engine
) -> None:
    h = Harness(migrated_engine, tmp_path)
    seen: list[str] = []
    orig = h.strategy.on_candle

    def spy(tf: str, view: MarketView) -> Any:
        seen.append(view.underlying)
        return orig(tf, view)

    h.strategy.on_candle = spy  # type: ignore[method-assign]
    h.engine.strategy_underlyings = {"NIFTY"}

    async def go() -> None:
        for u in ("NIFTY", "BANKNIFTY"):
            await h.index(100.0, ist(10, 0), u)
            await h.index(101.0, ist(10, 1, 5), u)  # closes the 10:00 candle

    asyncio.run(go())
    assert seen and set(seen) == {"NIFTY"}
    assert "BANKNIFTY" in h.engine.last_bar  # still candled (charts), just not traded


def test_setup_warms_up_only_tradable_underlyings(migrated_engine: Engine, tmp_path: Path) -> None:
    cfg = load_config()
    assert "BANKNIFTY" not in cfg.risk.tradable_underlyings
    activate(migrated_engine)
    rec = FakeRecorder()
    rec.underlyings = ("NIFTY", "BANKNIFTY")
    svc = EngineService(cfg, migrated_engine, smap(), None, rec, lambda: ist(9, 0), tmp_path)
    eng = asyncio.run(svc.setup())
    assert eng.strategy_underlyings == {"NIFTY"}


def test_warm_up_views_are_unreferenced_when_memory_is_released(
    migrated_engine: Engine, tmp_path: Path, monkeypatch: Any
) -> None:
    import sys

    from app.services import engine_service as es

    d = dt.date(2026, 12, 22)
    views = [MarketView("NIFTY", _bar(d, 1.0).ts, _bar(d, 1.0))]
    ud = UnderlyingData("NIFTY", [], {}, {d: _bar(d, 1.0)}, [d])
    ds = Dataset({"NIFTY": ud}, [], {}, {}, {})
    monkeypatch.setattr(es, "warmup_views", lambda *a, **k: ({"NIFTY": views}, ds))
    refs: list[int] = []
    monkeypatch.setattr(es, "release_memory", lambda: refs.append(sys.getrefcount(views)))
    activate(migrated_engine)
    svc = EngineService(
        load_config(), migrated_engine, smap(), None, FakeRecorder(), lambda: ist(9, 0), tmp_path
    )
    asyncio.run(svc.setup())
    assert refs == [2]  # only this test's own name (+ getrefcount's argument)


def test_charted_underlying_keeps_its_prior_day(
    migrated_engine: Engine, tmp_path: Path, monkeypatch: Any
) -> None:
    from app.services import engine_service as es

    d = dt.date(2026, 12, 22)
    calls: list[tuple[str, ...]] = []

    def fake_load(db: Any, us: tuple[str, ...], *a: Any, **k: Any) -> Dataset:
        calls.append(us)
        per = {u: UnderlyingData(u, [_bar(d, 5.0)], {}, {d: _bar(d, 50.0)}, [d]) for u in us}
        return Dataset(per, [], {}, {}, {})

    monkeypatch.setattr(es, "load_dataset", fake_load)
    activate(migrated_engine)
    rec = FakeRecorder()
    rec.underlyings = ("NIFTY", "BANKNIFTY")
    svc = EngineService(
        load_config(), migrated_engine, smap(), None, rec, lambda: ist(9, 0), tmp_path
    )
    eng = asyncio.run(svc.setup())
    assert calls == [("BANKNIFTY",)]
    pd = eng.history.prior_day("BANKNIFTY", dt.date(2026, 12, 23))
    assert pd is not None and pd.close == 50.0


def test_untraded_futures_candles_do_not_pile_up(tmp_path: Path, migrated_engine: Engine) -> None:
    from decimal import Decimal

    from app.adapters.base import TickData
    from app.core.types import InstrumentKey

    h = Harness(migrated_engine, tmp_path)
    h.engine.strategy_underlyings = {"NIFTY"}
    fut = InstrumentKey.future("BANKNIFTY", dt.date(2026, 12, 29))

    async def go() -> None:
        for m in range(30):
            t = ist(10, m, 5)
            h.at(t)
            await h.engine.on_tick(
                TickData(key=fut, exchange_ts=t, received_ts=t, ltp=Decimal(60000))
            )
            await h.index(60000.0, t, "BANKNIFTY")

    asyncio.run(go())
    assert len(h.engine.fut_bars.get("BANKNIFTY", {})) <= 2
