"""Price-action strategies with volume (D108)."""

from __future__ import annotations

import datetime as dt

from app.data.bars import Bar
from app.research.lab.base import Day, LabParams
from app.research.lab.price_action import (
    Profile,
    ValueAreaReentry,
    VolumeClimax,
    VolumeEngulfing,
    volume_profile,
)

T0 = dt.datetime(2026, 12, 8, 3, 45, tzinfo=dt.UTC)  # 09:15 IST


def bar(i: int, o: float, h: float, lo: float, c: float, v: int = 100, tf: int = 5) -> Bar:
    return Bar(T0 + dt.timedelta(minutes=tf * i), o, h, lo, c, v)


def test_volume_profile_finds_the_busy_price_and_a_70pct_value_area() -> None:
    bars = [bar(i, 100, 101, 99, 100, 1000) for i in range(10)]  # heavy trading at 99-101
    bars += [bar(10, 101, 110, 101, 109, 50), bar(11, 99, 99, 90, 91, 50)]  # thin tails
    p = volume_profile(bars)
    assert p is not None and 99 <= p.poc <= 101.5  # one 0.5-point bin either way
    assert p.val >= 97 and p.vah <= 103  # the tails are outside the value area
    assert volume_profile([]) is None


def _strat(cls: type, **extra: float) -> object:
    s = cls("x", LabParams(tf=5, rr=2.0, **extra))
    s.atr.value = 20.0  # type: ignore[attr-defined]
    return s


def test_climax_then_reversal_fades_the_move() -> None:
    s = _strat(VolumeClimax)
    s.vols.extend([100.0] * 20)  # type: ignore[attr-defined]
    assert s.on_tf_bar(bar(0, 100, 145, 99, 144, 400)) is None  # type: ignore[attr-defined]
    e = s.on_tf_bar(bar(1, 144, 145, 115, 118, 200))  # type: ignore[attr-defined]
    assert e is not None and e.direction == "LONG_PE" and e.stop > 145


def test_engulfing_needs_volume_and_a_level() -> None:
    s = _strat(VolumeEngulfing, min_rvol=1.5)
    s.prior = Bar(T0 - dt.timedelta(days=1), 100, 130, 100, 120)  # type: ignore[attr-defined]
    s.day = Day(T0.date(), 110, 115, 95)  # type: ignore[attr-defined]
    s.vols.extend([100.0] * 20)  # type: ignore[attr-defined]
    s.on_tf_bar(bar(0, 108, 109, 101, 102, 100))  # type: ignore[attr-defined]
    quiet = s.on_tf_bar(bar(1, 101, 112, 99, 111, 100))  # type: ignore[attr-defined]
    assert quiet is None  # the pattern at PDL, but normal volume
    s.on_tf_bar(bar(2, 108, 109, 101, 102, 100))  # type: ignore[attr-defined]
    e = s.on_tf_bar(bar(3, 101, 112, 99, 111, 300))  # type: ignore[attr-defined]
    assert e is not None and e.direction == "LONG_CE" and e.stop < 99


def test_value_area_80pct_rule_targets_the_far_edge() -> None:
    s = _strat(ValueAreaReentry)
    s.yday = Profile(poc=100, vah=110, val=90)  # type: ignore[attr-defined]
    s.day = Day(T0.date(), 120, 121, 119, minutes=5)  # type: ignore[attr-defined]
    s.vols.extend([100.0] * 20)  # type: ignore[attr-defined]
    assert s.on_tf_bar(bar(0, 120, 121, 112, 113)) is None  # type: ignore[attr-defined]
    s.day.minutes = 10  # type: ignore[attr-defined]
    assert s.on_tf_bar(bar(1, 113, 114, 105, 108)) is None  # one close inside
    e = s.on_tf_bar(bar(2, 108, 109, 103, 104))  # type: ignore[attr-defined]
    assert e is not None and e.direction == "LONG_PE" and e.target == 90 and e.stop > 110
    assert s.on_tf_bar(bar(3, 104, 105, 100, 101)) is None  # once a day
