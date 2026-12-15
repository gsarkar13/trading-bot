"""Intraday-momentum study and in-the-money strikes (D136)."""

from __future__ import annotations

import datetime as dt
from typing import Any

import pytest

from app.core.timeutil import IST
from app.data.bars import Bar
from app.research.miner import data as md
from app.research.miner import momentum
from app.research.miner.events import Event, TfPoint
from app.research.miner.pricing import Pricer


def day_bars(d: dt.date, closes: list[float]) -> list[Bar]:
    t0 = dt.datetime.combine(d, dt.time(9, 15), IST)
    return [Bar(t0 + dt.timedelta(minutes=j), c, c + 1, c - 1, c) for j, c in enumerate(closes)]


def test_momentum_features_use_only_the_past() -> None:
    d0, d1 = dt.date(2024, 1, 1), dt.date(2024, 1, 2)
    up_day = [100.0 + j * 0.1 for j in range(375)]
    data = md.build(day_bars(d0, [100.0] * 375) + day_bars(d1, up_day), [d1], {}, {})
    i = data.day_start[1] + 45  # 10:00
    f = momentum.slot_features(data, 1, i)
    assert f["first30"] == pytest.approx((up_day[29] / up_day[0] - 1) * 100)
    assert f["ret"] == pytest.approx((up_day[44] / up_day[0] - 1) * 100)  # minute before entry
    assert f["r30"] == pytest.approx((up_day[44] / up_day[14] - 1) * 100)
    later = list(up_day)
    later[45:] = [0.5] * 330  # whatever happens from the entry minute on
    data2 = md.build(day_bars(d0, [100.0] * 375) + day_bars(d1, later), [d1], {}, {})
    assert momentum.slot_features(data2, 1, i) == f


def test_momentum_events_call_and_put_each_slot() -> None:
    days = [dt.date(2024, 1, 1) + dt.timedelta(days=k) for k in range(12)]
    days = [d for d in days if d.weekday() < 5]
    bars: list[Bar] = []
    for n, d in enumerate(days):
        bars += day_bars(d, [100.0 + ((j + n) % 9) for j in range(375)])
    data = md.build(bars, [days[-1]], {}, {})
    trail = {
        di: [TfPoint(data.day_start[di] + 20, 99, 101, 100, 100, 100, 5.0)]
        for di in range(len(days))
    }
    evs, cuts = momentum.build_events(data, trail, days[-1])
    assert {"first30", "ret"} <= set(cuts)
    assert {e.pattern for e in evs} == {"mom_CE", "mom_PE"}
    assert all(e.entry_idx == e.signal + 1 and data.m.mod[e.entry_idx] >= 600 for e in evs)


def test_itm_strike_is_lower_for_calls_higher_for_puts() -> None:
    data = md.build(day_bars(dt.date(2024, 1, 1), [21012.0] * 375), [dt.date(2024, 1, 4)], {}, {})
    ce = Event(0, 15, "x", 1, 0, 9, 10, 21012.0, 21000.0, 5.0, (), (), 3)
    pe = Event(1, 15, "x", -1, 0, 9, 10, 21012.0, 21024.0, 5.0, (), (), 3)
    pr = Pricer(data, None, None, 0.5, "flattrade", None, itm=2)
    assert (pr.strike(ce), pr.strike(pe)) == (20900, 21100)
    atm = Pricer(data, None, None, 0.5, "flattrade")
    assert atm.strike(ce) == atm.strike(pe) == 21000


def test_diagnostic_pricing_modes() -> None:
    """D141: index mode scores the NIFTY move itself; nocost drops spread and charges."""
    from app.research.miner.exits import simulate
    from app.research.miner.pricing import LOT

    closes = [100.0] * 21 + [100 + j for j in range(1, 40)] + [139.0] * 315
    data = md.build(day_bars(dt.date(2024, 1, 1), closes), [dt.date(2024, 1, 8)], {}, {})
    e = Event(0, 15, "x", 1, 0, 19, 20, 100.0, 90.0, 5.0, (), (), 4)
    o = simulate(e, data, [], "fixed2R")

    class Charges:
        def option_round_trip(self, d: Any, broker: str, buy: Any, sell: Any) -> dict[str, Any]:
            return {"total": 20}

    idx = Pricer(data, None, Charges(), 0.5, "flattrade", mode="index")
    assert idx.rupees(e, o, None) == pytest.approx((o.legs[0].price - 100.0) * LOT)
    assert idx.formula_gap(e, o, 1.0) is None  # never compared with an index score
    bars = {
        t: Bar(t, 50.0 + i * 0.1, 60.0 + i * 0.1, 49.0, 50.0 + i * 0.1)
        for i, t in enumerate(data.m.ts)
    }
    real = Pricer(data, None, Charges(), 0.5, "flattrade").rupees(e, o, bars)
    free = Pricer(data, None, Charges(), 0.5, "flattrade", mode="nocost").rupees(e, o, bars)
    assert free is not None and real is not None
    assert free - real == pytest.approx(2 * 0.5 * LOT + 20)  # spread both ways + charges
