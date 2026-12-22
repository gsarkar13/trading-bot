"""Scalping study (D159): 1-minute setups, 2-5 minute exits."""

from __future__ import annotations

import datetime as dt
import itertools

from app.research.miner import data as md
from app.research.miner import evaluate as ev
from app.research.miner import exits, scalp
from app.research.miner.events import Event
from tests.test_miner import D, minutes


def day(closes: list[float]) -> md.MinerData:
    return md.build(minutes(D, closes), [D], {}, {})


def ev_at(data: md.MinerData, i: int, d: int = 1) -> Event:
    e = data.m.o[i]
    return Event(0, 1, "brk5_CE", d, 0, i - 1, i, e, e - d * 5, 0.1, (), (), 0)


def test_variant_names_round_trip() -> None:
    assert len(set(scalp.VARIANTS)) == len(scalp.VARIANTS) == 14
    assert scalp.parse("sl5_tp2x_5m") == (5.0, 10.0, 5)
    assert scalp.parse("sl8_time3m") == (8.0, 0.0, 3)
    for v in scalp.VARIANTS:
        s, t, n = scalp.parse(v)
        assert scalp.variant_name(s, t / s if t else 0.0, n) == v


def test_target_stop_and_time_limit() -> None:
    up = [100.0] * 60 + [100 + 3 * j for j in range(1, 20)] + [157.0] * 300
    data = day(up)
    out = scalp.simulate(ev_at(data, 60), data, "sl5_tp1x_3m")
    assert out.legs[0].why == "target" and out.r == 1.0
    short = scalp.simulate(ev_at(data, 60), data, "sl5_tp1x_2m")  # minutes 60 and 61 only
    assert short.legs[0].why == "time" and short.legs[0].idx == 62
    flat = day([100.0] * 375)
    t = scalp.simulate(ev_at(flat, 60), flat, "sl8_time3m")
    assert (t.legs[0].why, t.legs[0].idx) == ("time", 63)
    down = day([100.0] * 60 + [100 - 3 * j for j in range(1, 20)] + [43.0] * 300)
    s = scalp.simulate(ev_at(down, 60), down, "sl5_tp3x_5m")
    assert s.legs[0].why == "stop" and s.r < 0


def test_stop_comes_first_inside_a_minute() -> None:
    data = day([100.0] * 375)
    i = 60
    data.m.h[i], data.m.lo[i] = 130.0, 70.0  # both hit in one minute
    out = scalp.simulate(ev_at(data, i), data, "sl5_tp1x_2m")
    assert out.legs[0].why == "stop"


def test_out_at_1510() -> None:
    data = day([100.0] * 375)
    i = next(j for j, mod in enumerate(data.m.mod) if mod == 908)  # 15:08
    out = scalp.simulate(ev_at(data, i), data, "sl8_time5m")
    assert data.m.mod[out.legs[0].idx] == 910 and out.legs[0].why == "15:10"


def test_breakout_signal_without_look_ahead() -> None:
    closes = [100.0] * 375
    closes[120] = 110.0  # a 5- and 15-candle high breakout at 11:15
    data = day(closes)
    events, _ = scalp.build_events(data, D)
    brk = [e for e in events if e.pattern == "brk5_CE"]
    assert brk and brk[0].signal == 120 and brk[0].entry_idx == 121
    assert brk[0].entry == data.m.o[121]  # the next minute's open, nothing earlier
    assert all(e.entry_idx == e.signal + 1 for e in events)
    assert all(560 <= data.m.mod[e.signal] <= 900 for e in events)


def test_same_setup_not_twice_within_five_minutes() -> None:
    closes = [100.0 + 0.6 * j for j in range(375)]  # a new high every minute
    events, _ = scalp.build_events(day(closes), D)
    sigs = [e.signal for e in events if e.pattern == "brk5_CE"]
    assert all(b - a >= scalp.SPACING for a, b in itertools.pairwise(sigs))


def test_evaluator_scores_scalp_exits_then_back() -> None:
    try:
        ev.use_variants(scalp.VARIANTS)
        assert ev.VARIANTS == scalp.VARIANTS
        data = day([100.0] * 375)
        res = [ev.Result(ev_at(data, 60), [(10.0, 1.0)] * len(scalp.VARIANTS), [61] * 14)]
        out = ev.evaluate(data, res)
        assert [r["exit"] for r in out["exits"]] == scalp.VARIANTS
    finally:
        ev.use_variants(exits.VARIANTS)
    assert ev.VARIANTS == exits.VARIANTS


def test_mine_has_the_scalp_study() -> None:
    import pytest

    from app.tools import mine

    with pytest.raises(SystemExit):
        mine.main(["--scalp", "--chain"])  # one study per run


def test_time_bucket() -> None:
    assert scalp.time_bucket(560) == "t_0920_1000"
    assert scalp.time_bucket(899) == "t_1400_1500"
    assert dt.time(15, 0).hour * 60 == scalp.LAST
