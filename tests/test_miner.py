"""Setup miner (D126): patterns, day types, exits, option rupees, scoring."""

from __future__ import annotations

import datetime as dt
from collections import deque
from typing import Any

import pytest

from app.core.timeutil import IST
from app.data.bars import Bar
from app.research.miner import data as md
from app.research.miner import evaluate as ev
from app.research.miner.events import Candle, Event, TfPoint, find_events, patterns
from app.research.miner.exits import VARIANTS, simulate
from app.research.miner.pricing import LOT, Pricer

D = dt.date(2025, 3, 3)  # a Monday


def k(o: float, h: float, lo: float, c: float) -> Candle:
    return Candle(o, h, lo, c, 0.0, 0)


def names(last: list[Candle], atr: float = 10.0) -> set[str]:
    return {n for n, _, _ in patterns(deque(last, maxlen=5), atr)}


def test_hammer_engulfing_and_stars() -> None:
    assert "hammer" in names([k(100, 101, 90, 100.8)])
    assert "shooting_star" in names([k(100, 110, 99, 99.2)])
    assert "engulfing_bull" in names([k(105, 106, 99, 100), k(99.5, 108, 99, 106)])
    assert "engulfing_bear" in names([k(100, 106, 99, 105), k(105.5, 106, 97, 99)])
    star = [k(110, 111, 100, 101), k(100.5, 101.5, 99, 100.8), k(101, 109, 100.5, 108)]
    assert "morning_star" in names(star)
    assert "inside_break_up" in names(
        [k(100, 110, 95, 104), k(103, 108, 97, 105), k(105, 112, 104, 111)]
    )


def minutes(day: dt.date, closes: list[float], start: int = 555) -> list[Bar]:
    out = []
    for j, c in enumerate(closes):
        t = dt.datetime.combine(day, dt.time((start + j) // 60, (start + j) % 60), IST)
        out.append(Bar(t.astimezone(dt.UTC), c, c + 0.5, c - 0.5, c))
    return out


def test_day_types_count_trading_days_to_expiry() -> None:
    days = [dt.date(2025, 3, d) for d in (3, 4, 5, 6, 7, 10, 11)]  # Mon..Fri, Mon, Tue
    bars = [b for d in days for b in minutes(d, [100.0] * 375)]
    data = md.build(bars, [dt.date(2025, 3, 6), dt.date(2025, 3, 11)], {}, {})
    assert data.dte == [3, 2, 1, 0, 2, 1, 0]  # Fri 7 is two trading days before Tue 11
    assert [md.day_type(x) for x in data.dte] == [
        "Day2",
        "Day3",
        "Day4",
        "Day0",
        "Day3",
        "Day4",
        "Day0",
    ]


def one_day(closes: list[float]) -> md.MinerData:
    return md.build(minutes(D, closes), [D], {}, {})


def event(data: md.MinerData, entry_idx: int, stop: float, direction: int = 1) -> Event:
    return Event(
        0,
        5,
        "hammer",
        direction,
        0,
        entry_idx - 1,
        entry_idx,
        data.m.o[entry_idx],
        stop,
        10.0,
        (),
        (),
        0,
    )


def test_fixed_target_and_stop() -> None:
    closes = [100.0] * 21 + [100 + j for j in range(1, 40)] + [139.0] * 315
    data = one_day(closes)
    e = event(data, 20, 90.0)  # entry 100 (minute 20 opens at 100), risk 10
    o = simulate(e, data, [], "fixed2R")
    assert o.legs[0].why == "target" and o.legs[0].price == 120.0 and o.r == pytest.approx(2.0)
    down = one_day([100.0] * 21 + [100 - j for j in range(1, 40)] + [61.0] * 315)
    o = simulate(event(down, 20, 90.0), down, [], "atr")
    assert o.legs[0].why == "stop" and o.r == pytest.approx(-1.0)


def test_trailing_rides_the_move_and_half_books_early() -> None:
    closes = [100.0] * 21 + [100 + j for j in range(1, 200)] + [299.0] * 155
    data = one_day(closes)
    pts = [
        TfPoint(
            i, data.m.lo[i] - 4, data.m.h[i], data.m.c[i], data.m.c[i] - 20, data.m.c[i] - 30, 10.0
        )
        for i in range(24, 375, 5)
    ]
    e = event(data, 20, 90.0)
    full = simulate(e, data, pts, "swing")
    assert full.legs[0].why == "15:10" and full.r > 15  # rode the whole trend
    half = simulate(e, data, pts, "swing+half1R")
    assert [leg.why for leg in half.legs] == ["book half", "15:10"]
    assert half.legs[0].price == 110.0 and half.r == pytest.approx((1 + full.r) / 2)


def test_every_variant_runs() -> None:
    data = one_day([100.0 + (j % 7) for j in range(375)])
    e = event(data, 30, 95.0)
    assert len({simulate(e, data, [], v).variant for v in VARIANTS}) == len(VARIANTS)


class FakeStore:
    def __init__(self, data: md.MinerData) -> None:
        self.bars = {
            ts: Bar(ts, 50.0 + i * 0.1, 60.0 + i * 0.1, 49.0, 50.0 + i * 0.1)
            for i, ts in enumerate(data.m.ts)
        }
        self.asked: list[tuple[dt.date, float, str]] = []

    def contract(self, expiry: dt.date, strike: float, ot: str) -> dict[dt.datetime, Bar]:
        self.asked.append((expiry, strike, ot))
        return self.bars


class FakeCharges:
    def option_round_trip(self, d: dt.date, broker: str, buy: Any, sell: Any) -> dict[str, Any]:
        return {"total": 20}


def test_rupees_from_real_candles_before_expiry_day() -> None:
    closes = [100.0] * 21 + [100 + j for j in range(1, 40)] + [139.0] * 315
    nxt = D + dt.timedelta(days=1)
    data = md.build(minutes(D, closes), [nxt], {}, {})  # D is Day4: its week's contract
    store = FakeStore(data)
    pr = Pricer(data, store, FakeCharges(), 0.5, "flattrade")
    e = event(data, 20, 90.0)
    o = simulate(e, data, [], "fixed2R")
    rs = pr.rupees(e, o, pr.bars(e))
    assert store.asked == [(nxt, 100, "CE")]
    exit_idx = o.legs[0].idx
    buy, sell = 50.0 + 20 * 0.1 + 0.5, 50.0 + exit_idx * 0.1 - 0.5
    assert rs == pytest.approx((sell - buy) * LOT - 20)


def test_day0_never_trades_the_expiring_contract() -> None:
    """Expiry day = Day0 (D131): next week's contract, Black-Scholes priced."""
    from app.research.options import RISK_FREE, bs_price, years_to_expiry

    closes = [100.0] * 21 + [100 + j for j in range(1, 40)] + [139.0] * 315
    data = one_day(closes)  # D is its own expiry
    store = FakeStore(data)
    nxt = D + dt.timedelta(days=7)
    store.expiry_for = lambda d, nxt_on_expiry: nxt  # type: ignore[attr-defined]
    store.atm_iv = lambda at: 0.15  # type: ignore[attr-defined]
    pr = Pricer(data, store, FakeCharges(), 0.5, "flattrade")
    e = event(data, 20, 90.0)
    assert pr.bars(e) is None and store.asked == []  # the expiring contract is not read
    o = simulate(e, data, [], "fixed2R")
    rs = pr.rupees(e, o, None)
    t_in, t_out = data.m.ts[20], data.m.ts[o.legs[0].idx]
    buy = bs_price(100.0, 100, years_to_expiry(t_in, nxt), 0.15, RISK_FREE, True) + 0.5
    sell = bs_price(o.legs[0].price, 100, years_to_expiry(t_out, nxt), 0.15, RISK_FREE, True) - 0.5
    assert rs == pytest.approx((sell - buy) * LOT - 20)


def test_day0_formula_bias_is_measured_on_day1_and_taken_off() -> None:
    """The Day0 formula is checked against real Day1 trades; its average error per exit
    and direction comes off every Day0 result, and too few checks drop Day0 (D133)."""
    from app.research.miner.pricing import MIN_CHECKS, calibrate

    closes = [100.0] * 21 + [100 + j for j in range(1, 40)] + [139.0] * 315
    d1 = md.build(minutes(D, closes), [D + dt.timedelta(days=7)], {}, {})
    d1.dte[0] = 4  # Day1: four trading days to its expiry
    store = FakeStore(d1)
    store.atm_iv = lambda at: 0.15  # type: ignore[attr-defined]
    pr = Pricer(d1, store, FakeCharges(), 0.5, "flattrade")
    e = event(d1, 20, 90.0)
    o = simulate(e, d1, [], "fixed2R")
    assert pr.model_check(e, o, 1000.0) is None  # the first day has no previous close
    d1.dte[0] = 3
    pr._iv[0] = 0.15
    assert pr.model_check(e, o, 1000.0) is None  # only Day1 trades are used
    d1.dte[0] = 4
    gap = pr.model_check(e, o, 1000.0)
    assert gap == pytest.approx(pr._bs(e, o, D + dt.timedelta(days=7), 0.15) - 1000.0)
    assert pr.model_check(e, o, 1000.0, until=D - dt.timedelta(days=1)) is None  # after discovery
    d0 = one_day(closes)  # an expiry day
    e0 = event(d0, 20, 90.0)
    rows = [(500.0, 1.0), (300.0, 2.0)]
    r = ev.Result(e0, list(rows))
    bias = calibrate([r], {(0, 1): [120.0] * MIN_CHECKS, (1, 1): [50.0] * 3}, d0)
    assert bias[(0, 1)] == 120.0 and bias[(1, 1)] is None
    assert r.by_variant == [(380.0, 1.0), (None, 2.0)]  # too few checks: dropped
    normal = ev.Result(event(d1, 20, 90.0), list(rows))
    calibrate([normal], {(0, 1): [120.0] * MIN_CHECKS}, d1)
    assert normal.by_variant == rows  # real-priced days are untouched


def test_find_events_has_no_look_ahead() -> None:
    days = [D + dt.timedelta(days=j) for j in range(40) if (D + dt.timedelta(days=j)).weekday() < 5]
    bars = []
    for n, d in enumerate(days):
        bars += minutes(d, [100 + ((j + n * 7) % 23) * 1.5 for j in range(375)])
    data = md.build(bars, [days[-1]], {}, {})
    found = find_events(data, (5, 15))
    assert found.events
    for e in found.events:
        assert e.entry_idx == e.signal + 1  # enters on the minute after the candle completed
        assert data.m.day[e.entry_idx] == e.day
        assert 570 <= data.m.mod[e.entry_idx] <= 885


def test_scoring_one_trade_per_setup_per_day_and_periods() -> None:
    days = [dt.date(2023, 1, 2) + dt.timedelta(days=j) for j in range(1400)]
    days = [d for d in days if d.weekday() < 5][:900]
    data = md.MinerData(
        md.Minute(), days, [0] * 900, [0] * 900, [1] * 900, [None] * 900, [None] * 900, [None] * 900
    )
    results = []
    for di in range(900):
        for _ in range(2):  # two events a day: only the first counts
            e = Event(
                len(results),
                15,
                "hammer",
                1,
                di,
                0,
                1,
                100.0,
                90.0,
                10.0,
                ("pdl",),
                ("with_trend",),
                1,
            )
            win = di % 2 == 0
            results.append(ev.Result(e, [(300.0 if win else -100.0, 1.0)] * len(VARIANTS)))
    out = ev.evaluate(data, results, disc_end=days[500], val_end=days[700], max_out=5)
    best = out["survivors"][0]
    assert best.all.n == 900  # one per day
    assert best.level == "A" and best.all.win == pytest.approx(0.5)
    assert {s.lots for s in out["survivors"]} == {1, 2}


def test_mine_refuses_the_trading_server_in_market_hours() -> None:
    from app.tools.mine import refused

    mon_noon = dt.datetime(2026, 12, 14, 12, 0, tzinfo=IST)
    mon_eve = dt.datetime(2026, 12, 14, 16, 0, tzinfo=IST)
    assert refused("research", False, mon_noon) is None  # laptop: any time
    assert refused("execution", False, mon_eve)  # server needs --on-server
    assert refused("execution", True, mon_noon)  # and never in market hours
    assert refused("execution", True, mon_eve) is None


def test_idle_years_count_against_four_of_five() -> None:
    """A setup that trades (profitably) in only 3 of the history's 5 years is not Level A."""
    days = [dt.date(2022, 1, 3) + dt.timedelta(days=j) for j in range(1900)]
    days = [d for d in days if d.weekday() < 5]
    n = len(days)
    data = md.MinerData(
        md.Minute(), days, [0] * n, [0] * n, [1] * n, [None] * n, [None] * n, [None] * n
    )
    results = []
    for di, d in enumerate(days):
        if d.year not in (2023, 2024, 2025):
            continue
        e = Event(len(results), 15, "hammer", 1, di, 0, 1, 100.0, 90.0, 10.0, (), (), 1)
        results.append(ev.Result(e, [(300.0 if di % 2 else -100.0, 1.0)] * len(VARIANTS)))
    out = ev.evaluate(data, results, disc_end=dt.date(2024, 6, 30), val_end=dt.date(2025, 3, 31))
    assert out["confirmed_in_validation"] > 0
    assert out["level_a_or_b"] == 0


def test_luck_check_and_combined_view() -> None:
    days = [dt.date(2022, 1, 3) + dt.timedelta(days=j) for j in range(1900)]
    days = [d for d in days if d.weekday() < 5]
    n = len(days)
    data = md.MinerData(
        md.Minute(), days, [0] * n, [0] * n, [1] * n, [None] * n, [None] * n, [None] * n
    )
    results = []
    for di in range(n):
        good = Event(len(results), 15, "hammer", 1, di, 0, 1, 100.0, 90.0, 10.0, ("pdl",), (), 1)
        results.append(
            ev.Result(
                good, [(300.0 if di % 2 else -100.0, 1.0)] * len(VARIANTS), [5] * len(VARIANTS)
            )
        )
        bad = Event(len(results), 15, "hammer", 1, di, 0, 1, 100.0, 90.0, 10.0, ("pdh",), (), 1)
        results.append(ev.Result(bad, [(-150.0, -1.0)] * len(VARIANTS), [5] * len(VARIANTS)))
    real = ev.evaluate(data, results)
    assert real["level_a_or_b"] > 0
    # shuffled: the 'pdl' label no longer picks the winning trades
    luck = ev.luck_check(data, results, 2)
    assert luck == [[], []]
    rows, bar = ev.strictness(real["t_values"], luck)
    assert bar is not None and rows[0]["real"] == real["level_a_or_b"]
    rows, bar = ev.strictness([2.1, 2.2], [[2.0, 2.5, 3.1], [2.4]])
    assert bar is None  # real never clearly beats luck
    one = [s for s in real["survivors"] if s.lots == 1]
    pf = ev.portfolio(one, results, data)
    assert pf["trades"] == sum(s.all.n for s in one) and pf["max_open_at_once"] >= 1
    assert pf["net"] == round(sum(s.all.net for s in one))


def test_same_minute_trades_count_as_open() -> None:
    days = [dt.date(2024, 1, 1)]
    data = md.MinerData(md.Minute(), days, [0], [0], [1], [None], [None], [None])
    results = [
        ev.Result(
            Event(0, 5, "hammer", 1, 0, 0, 10, 100.0, 90.0, 10.0, (), (), 1), [(50.0, 1.0)], [10]
        ),
        ev.Result(
            Event(1, 5, "hammer", 1, 0, 0, 10, 100.0, 90.0, 10.0, (), (), 1), [(50.0, 1.0)], [12]
        ),
    ]
    s = ev.Survivor(
        "5m|hammer|*|*", ev.VARIANTS[0], 1, "A", 0.0, ev.Stats(), [], {}, {}, 0.0, 0.0, 0.0, [0, 1]
    )
    assert ev.portfolio([s], results, data)["max_open_at_once"] == 2


def test_luck_shuffle_is_a_permutation_of_outcomes() -> None:
    days = [dt.date(2023, 1, 2) + dt.timedelta(days=j) for j in range(10)]
    data = md.MinerData(
        md.Minute(), days, [0] * 10, [0] * 10, [1] * 10, [None] * 10, [None] * 10, [None] * 10
    )
    results = []
    for di in range(10):
        for _ in range(di % 3 + 1):  # days with 1, 2 or 3 trades
            e = Event(len(results), 15, "hammer", 1, di, 0, 1, 100.0, 90.0, 10.0, (), (), 1)
            results.append(ev.Result(e, [(float(len(results)), 0.0)], [0]))
    for seed in range(5):
        got = ev.shuffled(results, data, seed, days[-1], days[-1])
        assert sorted(r.by_variant[0][0] for r in got) == sorted(
            r.by_variant[0][0] for r in results
        )
        assert [r.event.id for r in got] == [r.event.id for r in results]
