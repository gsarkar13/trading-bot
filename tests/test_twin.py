"""Twin test: the live engine and the backtester agree trade by trade on the same history,
and every difference is explained (D88)."""

from __future__ import annotations

import datetime as dt
import itertools
import random
from pathlib import Path

from sqlalchemy import Engine, event

from app.config.loader import load_config
from app.core.timeutil import IST, to_ist
from app.data.bars import Bar
from app.data.resample import daily
from app.engine.risk import entry_block_reason
from app.research.dataset import Dataset, UnderlyingData
from app.research.twin import TwinTrade, compare, path, run_twin, write_report

M = dt.timedelta(minutes=1)


def synthetic(days: int, seed: int = 3) -> tuple[Dataset, list[dt.date]]:
    rnd = random.Random(seed)
    idx: list[Bar] = []
    fut: dict[dt.datetime, Bar] = {}
    vix: list[Bar] = []
    px, d, tdays = 24000.0, dt.date(2026, 6, 1), []
    while len(tdays) < days:
        if d.weekday() < 5:
            tdays.append(d)
            drift = rnd.gauss(0, 0.5)
            t0 = dt.datetime.combine(d, dt.time(9, 15), IST).astimezone(dt.UTC)
            px += rnd.gauss(0, 60)
            for i in range(375):
                o = px
                px += rnd.gauss(drift, 4)
                h = max(o, px) + abs(rnd.gauss(0, 2.5))
                lo = min(o, px) - abs(rnd.gauss(0, 2.5))
                ts = t0 + i * M
                o, h, lo, c = (round(x, 2) for x in (o, h, lo, px))
                idx.append(Bar(ts, o, h, lo, c))
                fut[ts] = Bar(ts, o, h, lo, c, int(rnd.uniform(3e3, 9e3)))
                vix.append(Bar(ts, 14, 14, 14, 14))
        d += dt.timedelta(days=1)
    u = UnderlyingData("NIFTY", idx, fut, {to_ist(x.ts).date(): x for x in daily(idx)}, tdays)
    vd = {to_ist(x.ts).date(): x for x in daily(vix)}
    return Dataset({"NIFTY": u}, vix, vd, {}, {}), tdays


def test_tick_path_rebuilds_the_candle() -> None:
    b = Bar(dt.datetime(2026, 8, 3, 4, 0, tzinfo=dt.UTC), 100.0, 112.0, 95.0, 104.0)
    p = path(b, 2.0)
    secs = [s for s, _ in p]
    prices = [x for _, x in p]
    assert p[0] == (0.5, 100.0) and prices[-1] == 104.0
    assert max(prices) == 112.0 and min(prices) == 95.0
    assert secs == sorted(secs) and secs[-1] < 59  # all inside the minute, in order
    assert prices.index(95.0) < prices.index(112.0)  # up candle: the low comes first
    assert all(abs(a - z) <= 2.0 + 1e-9 for a, z in itertools.pairwise(prices[1:]))


def _t(sid: str, minute: dt.datetime, exit_class: str = "STOP", net: float = -500.0) -> TwinTrade:
    return TwinTrade(
        sid,
        "LONG_CE",
        minute,
        minute + 5 * M,
        exit_class,
        "",
        24000,
        "2026-08-06",
        100,
        95,
        net,
        24000,
        23990,
    )


def test_compare_explains_every_difference() -> None:
    t0 = dt.datetime(2026, 8, 3, 5, 0, tzinfo=dt.UTC)
    eng = [_t("a", t0), _t("a", t0 + 30 * M, "TARGET", 900), _t("b", t0 + 60 * M)]
    bt = [_t("a", t0), _t("a", t0 + 30 * M, "STOP", -500), _t("c", t0 + 90 * M)]
    diffs = compare(
        eng,
        bt,
        engine_signals={("c", t0 + 90 * M): "BLOCKED: spread 1.80% > 1.5%"},
        bt_rejects={("b", t0 + 60 * M): "COOLDOWN"},
    )
    kinds = {(d.strategy, d.kind, d.category) for d in diffs}
    assert ("a", "MATCH", "match") in kinds
    assert ("a", "MATCH_DIFFERS", "EXIT_TYPE_DIFFERS") in kinds
    assert ("b", "ENGINE_ONLY", "BACKTEST_SKIPPED:COOLDOWN") in kinds
    assert ("c", "BACKTEST_ONLY", "ENGINE_BLOCKED_SPREAD") in kinds


def test_engine_and_backtester_agree_on_synthetic_days(tmp_path: Path) -> None:
    ds, days = synthetic(48)
    cfg = load_config()
    rep = run_twin(cfg, ds, days[45], days[-1], work_dir=tmp_path / "w")
    s = rep.summary()
    assert s["compared"] >= 10, s  # the strategies trade on these days
    assert rep.problems == [], [d.row() for d in rep.problems][:5]
    assert all(v["engine_trades"] == v["backtest_trades"] for v in rep.per_strategy.values())
    assert rep.portfolio["trades"] > 0
    j, c = write_report(rep, tmp_path / "out")
    assert j.exists() and c.read_text(encoding="utf-8").startswith("kind,category")


def test_an_entry_in_the_last_entry_minute_is_allowed() -> None:
    tg = load_config().time_guards  # last entry 14:45, as the backtest counts candles
    d = dt.date(2026, 8, 3)
    assert entry_block_reason(dt.datetime.combine(d, dt.time(14, 45, 2), IST), tg) is None
    assert entry_block_reason(dt.datetime.combine(d, dt.time(14, 46, 0), IST), tg)


def test_position_row_is_written_only_when_it_changes(migrated_engine: Engine) -> None:
    from decimal import Decimal

    from app.config.schema import ExecutionMechanics
    from app.engine.oms import PositionMachine
    from app.engine.store import DbOrderStore, PositionMeta

    now = dt.datetime(2026, 8, 3, 5, 0, tzinfo=dt.UTC)
    store = DbOrderStore(migrated_engine, lambda: now)
    m = PositionMachine(
        "P1", 65, Decimal("0.05"), 65, Decimal("80"), ExecutionMechanics(), lambda: "T1"
    )
    store.open_position(
        m,
        "OPT|NIFTY|2026-08-06|24000|CE",
        PositionMeta("LAP1", "PAPER", "PAPER", "paper", "x", "s", "MIS", Decimal(1), None, "h"),
        now,
    )
    commits: list[int] = []
    event.listen(migrated_engine, "commit", lambda conn: commits.append(1))
    store.sync_position(m)
    first = len(commits)
    store.sync_position(m)
    store.sync_position(m)
    assert len(commits) == first  # nothing changed: no writes


def test_daily_check_finds_paper_and_backtest_agree(tmp_path: Path) -> None:
    """End to end: the twin leaves a real engine database behind (trades, signals, exit
    reasons); with the day's candles stored in it, the daily check must match them all."""
    from app.data.store import upsert_bars
    from app.db.session import make_engine
    from app.research.daily_check import message, run_daily_check

    ds, days = synthetic(47, seed=5)
    cfg = load_config()
    day = days[-1]
    run_twin(cfg, ds, days[45], day, work_dir=tmp_path / "w")
    db = make_engine(f"sqlite:///{tmp_path / 'w' / 'twin.db'}")
    u = ds.per_underlying["NIFTY"]
    upsert_bars(db, "INDEX|NIFTY", "1m", "fyers_hist", u.bars)
    upsert_bars(db, "FUTC|NIFTY", "1m", "fyers_hist", list(u.futures.values()))
    upsert_bars(db, "INDEX|INDIAVIX", "1m", "fyers_hist", ds.vix_1m)
    s = run_daily_check(db, cfg, day)
    assert s["compared"] > 0 and s["matched"] == s["compared"], s["differences"][:3]
    assert s["serious"] == 0 and not s["left_open"]
    ex = s["execution"]["SHADOW"]
    assert ex["filled"] > 0 and ex["avg_entry_slippage_inr"] is not None
    assert abs(ex["avg_entry_slippage_inr"]) < 1  # the paper fill is at the quoted ask
    _, text = message(s)
    assert f"{s['matched']} of {s['compared']} trade(s) match" in text
    assert "reports/daily_check/" in text


def test_sideways_filter_passes_signals_only_in_a_trend() -> None:
    from app.config.schema import PdhPdlParams
    from app.research.lab.catalog import full_catalog
    from app.research.lab.regime import RegimeFilter
    from app.strategies.base import MarketView
    from tests.test_strategies_table import _Dummy  # a plugin that signals on every candle

    cat = full_catalog(load_config())
    side = [d for d in cat if d.bucket == "sideways"]
    assert len(side) == 11 and all(d.id.endswith("_trend") for d in side)
    t0 = dt.datetime(2026, 8, 3, 3, 45, tzinfo=dt.UTC)  # 09:15 IST

    def run(step: float) -> int:
        f = RegimeFilter(_Dummy(PdhPdlParams(), "h"), 20.0)
        px, n = 24000.0, 0
        for i in range(375 * 2):
            ts = t0 + i * M
            o, px = px, px + step * (1 if i % 7 else -1)  # step 0 = flat, else a trend
            b = Bar(ts, o, max(o, px) + 1, min(o, px) - 1, px)
            v = MarketView("NIFTY", ts + M, b, None, None, None)
            n += len(f.on_candle("1m", v))
        return n

    assert run(0.0) == 0  # sideways: the ADX stays low, nothing passes
    assert run(3.0) > 0  # a steady trend: signals pass
