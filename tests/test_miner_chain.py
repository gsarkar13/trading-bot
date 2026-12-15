"""Option-chain study (D128): features, tags, events and timed exits."""

from __future__ import annotations

import datetime as dt

import pytest

from app.core.timeutil import IST
from app.data.bars import Bar
from app.research.miner import chain
from app.research.miner import data as md
from app.research.miner.events import Event, TfPoint
from app.research.miner.exits import simulate


def snap(spot: float, ce: dict[int, float], pe: dict[int, float], iv: float = 15.0) -> chain.Snap:
    s = chain.Snap(spot)
    s.ce = {k: (oi, iv, 100.0) for k, oi in ce.items()}
    s.pe = {k: (oi, iv + 1, 90.0) for k, oi in pe.items()}
    return s


def test_features_oi_pcr_support_resistance_iv() -> None:
    strikes = range(19800, 20250, 50)
    prev = snap(20010, {k: 1000.0 for k in strikes}, {k: 1000.0 for k in strikes}, iv=14.0)
    ce = {k: 1000.0 for k in strikes} | {20100: 5000.0}  # call wall 90 points up
    pe = {k: 1000.0 for k in strikes} | {19950: 4000.0, 20000: 3000.0}  # put writing
    now = snap(20010, ce, pe)
    f = chain.features(now, prev, prev)
    assert f["pcr"] == pytest.approx(sum(pe.values()) / sum(ce.values()))
    assert f["pwrite"] == pytest.approx((3000 + 4000 + 1000 - 3000) / 9000)
    assert f["res"] == pytest.approx(90 / 20010 * 100)
    assert f["sup"] == pytest.approx(60 / 20010 * 100)  # 19950 holds the most put OI below
    assert f["div"] == pytest.approx(1.0)
    assert f["used"] == 0.0 and f["ret"] == 0.0


def test_tags_from_discovery_tertiles() -> None:
    cuts = chain.tertiles([float(x) for x in range(90)])
    assert cuts == (30.0, 60.0)
    assert [chain.tag("pcr", x, cuts) for x in (5.0, 45.0, 75.0)] == ["pcr_lo", "pcr_mid", "pcr_hi"]
    assert chain.tertiles([1.0] * 10) is None


def test_build_events_call_and_put_per_slot_no_look_ahead() -> None:
    days = [dt.date(2024, 1, 1) + dt.timedelta(days=j) for j in range(60)]
    days = [d for d in days if d.weekday() < 5]
    bars = []
    for d in days:
        for j in range(375):
            t = dt.datetime.combine(d, dt.time((555 + j) // 60, (555 + j) % 60), IST)
            c = 20000 + (j % 17)
            bars.append(Bar(t.astimezone(dt.UTC), c, c + 1, c - 1, c))
    data = md.build(bars, [days[-1]], {}, {})
    snaps = {}
    for di in range(len(days)):
        for mod in {chain.OPEN_MOD} | {s - 1 for s in chain.SLOTS} | {s - 31 for s in chain.SLOTS}:
            k = 1000.0 + di * 10 + mod
            snaps[(di, mod)] = snap(20000, {20000: k, 20050: k}, {20000: k * 1.1, 19950: k})
    trail = {di: [TfPoint(data.day_start[di] + 10, 0, 0, 0, 0, 0, 20.0)] for di in range(len(days))}
    evs = chain.build_events(data, snaps, trail, days[20])
    assert len(evs) == 2 * len(days) * len(chain.SLOTS)
    for e in evs:
        assert data.m.mod[e.entry_idx] in chain.SLOTS and e.signal == e.entry_idx - 1
        assert e.risk == pytest.approx(20.0)
        assert e.pattern == ("chain_CE" if e.direction > 0 else "chain_PE")
    assert any(loc.startswith("pcr_") for loc in evs[0].locations)


def test_timed_exit() -> None:
    d = dt.date(2024, 1, 2)
    bars = [
        Bar(
            dt.datetime.combine(d, dt.time((555 + j) // 60, (555 + j) % 60), IST).astimezone(
                dt.UTC
            ),
            100,
            100.5,
            99.5,
            100,
        )
        for j in range(375)
    ]
    data = md.build(bars, [d], {}, {})
    e = Event(0, 15, "chain_CE", 1, 0, 39, 40, 100.0, 80.0, 20.0, (), (), 0)
    o = simulate(e, data, [], "time30")
    assert o.legs[0].why == "time" and o.legs[0].idx == 70
