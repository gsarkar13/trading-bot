"""Price-action strategies with VOLUME (D108): candle formations and patterns confirmed by
the near-month future's volume, and levels from yesterday's volume profile.

The lab's older candle families (engulfing, pin bar, inside bar, three-candle) use no
volume. These add it in the ways traders read it:
  * relative volume (RVOL): a candle's volume / the median of the last 20 candles
  * a climax: a wide candle on very high volume, then a reversal (exhaustion)
  * a dry-up: a pullback on falling volume, then a candle with volume resuming the trend
  * the volume profile of yesterday: point of control (POC) and value area (70% of the
    volume, VAH/VAL), the levels market-profile traders work from
Same conventions as `families.py`: LONG_CE bullish, LONG_PE bearish, the stop on the
index, target rr x risk unless a level is the target, one trade per direction per day.
"""

from __future__ import annotations

import datetime as dt
import statistics
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass

from app.core.timeutil import to_ist
from app.data.bars import Bar
from app.research.lab.base import Entry, LabStrategy
from app.research.lab.ind import EMA

RVOL_LOOKBACK = 20


@dataclass(frozen=True)
class Profile:
    poc: float
    vah: float
    val: float


def volume_profile(bars: Sequence[Bar], bins: int = 40, area: float = 0.70) -> Profile | None:
    """Volume by price over `bars` (each candle's volume spread evenly over its range;
    a candle without volume counts 1, so a day without futures volume still has a shape).
    POC = the busiest price; the value area grows from it, one neighbour at a time (the
    larger first), until it holds `area` of the volume."""
    if not bars:
        return None
    lo, hi = min(b.low for b in bars), max(b.high for b in bars)
    if hi <= lo:
        return Profile(lo, hi, lo)
    step = (hi - lo) / bins
    vol = [0.0] * bins
    for b in bars:
        i0 = min(bins - 1, int((b.low - lo) / step))
        i1 = min(bins - 1, int((b.high - lo) / step))
        w = (float(b.volume) or 1.0) / (i1 - i0 + 1)
        for i in range(i0, i1 + 1):
            vol[i] += w
    total = sum(vol)
    poc = max(range(bins), key=lambda i: vol[i])
    a, z, got = poc, poc, vol[poc]
    while got < area * total and (a > 0 or z < bins - 1):
        down = vol[a - 1] if a > 0 else -1.0
        up = vol[z + 1] if z < bins - 1 else -1.0
        if up >= down:
            z += 1
            got += up
        else:
            a -= 1
            got += down
    poc_price = lo + (poc + 0.5) * step
    return Profile(round(poc_price, 2), round(lo + (z + 1) * step, 2), round(lo + a * step, 2))


def _bull(b: Bar) -> bool:
    return b.close > b.open


def _bear(b: Bar) -> bool:
    return b.close < b.open


def _body(b: Bar) -> float:
    return abs(b.close - b.open)


class VolumeLab(LabStrategy):
    """Adds relative volume on the strategy's candles and yesterday's volume profile."""

    def setup(self) -> None:
        self.vols: deque[float] = deque(maxlen=RVOL_LOOKBACK)
        self.minutes: list[Bar] = []
        self.minutes_date: dt.date | None = None
        self.yday: Profile | None = None
        self.ex = self.p.model_extra or {}
        self.family_setup()

    def family_setup(self) -> None:
        pass

    def rvol(self, b: Bar) -> float | None:
        """This candle's volume against the median of the previous 20 (None until 10)."""
        if len(self.vols) < 10:
            return None
        med = statistics.median(self.vols)
        return b.volume / med if med > 0 else None

    def on_1m(self, b: Bar) -> Entry | None:
        d = to_ist(b.ts).date()
        if d != self.minutes_date:
            if self.minutes:
                self.yday = volume_profile(self.minutes)
            self.minutes, self.minutes_date = [], d
        self.minutes.append(b)
        return None

    def on_tf_bar(self, b: Bar) -> Entry | None:
        rv = self.rvol(b)
        e = self.rule(b, rv)
        self.vols.append(float(b.volume))
        return e

    def rule(self, b: Bar, rv: float | None) -> Entry | None:
        raise NotImplementedError

    def levels(self) -> list[float]:
        """Yesterday's high/low, today's VWAP and 15-minute opening range."""
        out = []
        if self.prior is not None:
            out += [self.prior.high, self.prior.low]
        if self.day is not None:
            if self.day.vwap is not None:
                out.append(self.day.vwap)
            if 15 in self.day.ranges and self.day.minutes >= 15:
                out += list(self.day.ranges[15])
        return out


class VolumeEngulfing(VolumeLab):
    """Engulfing candle at a level (PDH/PDL, VWAP, 15-min opening range) on volume at
    least `min_rvol` x normal: a level defended with size. Stop beyond the pattern."""

    family = "Volume-confirmed engulfing at levels"

    def family_setup(self) -> None:
        self.last: Bar | None = None
        self.min_rvol = float(self.ex.get("min_rvol", 1.5))

    def rule(self, b: Bar, rv: float | None) -> Entry | None:
        p, self.last = self.last, b
        if p is None or rv is None or rv < self.min_rvol or self.a <= 0:
            return None
        tol = 0.25 * self.a
        for lvl in self.levels():
            bull = _bear(p) and _bull(b) and b.close > p.open and b.open <= p.close
            bear = _bull(p) and _bear(b) and b.close < p.open and b.open >= p.close
            if bull and b.low - tol <= lvl <= b.close:
                return Entry("LONG_CE", min(b.low, p.low) - 0.1 * self.a, {"rvol": rv})
            if bear and b.close <= lvl <= b.high + tol:
                return Entry("LONG_PE", max(b.high, p.high) + 0.1 * self.a, {"rvol": rv})
        return None


class VolumeClimax(VolumeLab):
    """Exhaustion: a candle >= 1.8 x ATR wide on >= `min_rvol` x volume closing near its
    extreme, then the next candle closes back past the climax candle's middle. Fade it;
    stop beyond the climax extreme."""

    family = "Volume climax reversal"

    def family_setup(self) -> None:
        self.climax: Bar | None = None
        self.min_rvol = float(self.ex.get("min_rvol", 2.5))

    def rule(self, b: Bar, rv: float | None) -> Entry | None:
        c, self.climax = self.climax, None
        if c is not None:
            mid = (c.high + c.low) / 2
            if _bull(c) and _bear(b) and b.close < mid:
                return Entry("LONG_PE", c.high + 0.1 * self.a, {"climax_rvol": rv})
            if _bear(c) and _bull(b) and b.close > mid:
                return Entry("LONG_CE", c.low - 0.1 * self.a, {"climax_rvol": rv})
        rng = b.high - b.low
        if rv is not None and rv >= self.min_rvol and self.a > 0 and rng >= 1.8 * self.a:
            near_top = b.close >= b.high - 0.25 * rng
            near_bottom = b.close <= b.low + 0.25 * rng
            if (_bull(b) and near_top) or (_bear(b) and near_bottom):
                self.climax = b
        return None


class VolumeDryUpPullback(VolumeLab):
    """Trend (20-EMA over 50-EMA, price on the VWAP's side) pulls back to the 20-EMA on
    falling, below-normal volume (sellers absent), then a candle with normal-or-higher
    volume closes beyond the previous candle: rejoin the trend. Stop beyond the pullback."""

    family = "Low-volume pullback in trend"

    def family_setup(self) -> None:
        self.e20, self.e50 = EMA(20, 1), EMA(50, 1)
        self.pull: list[Bar] = []

    def rule(self, b: Bar, rv: float | None) -> Entry | None:
        e20, e50 = self.e20.update(b.close), self.e50.update(b.close)
        vw = self.day.vwap if self.day else None
        prev = self.pull[-1] if self.pull else None
        if e20 is None or e50 is None or vw is None or rv is None:
            return None
        up, down = e20 > e50 and b.close > vw, e20 < e50 and b.close < vw
        quiet = rv < 0.9 and (prev is None or b.volume <= prev.volume)
        n = len(self.pull)
        if up and n >= 2 and rv >= 1.0 and _bull(b) and prev is not None and b.close > prev.high:
            low = min(x.low for x in self.pull)
            self.pull = []
            if low <= e20 + 0.2 * self.a:
                return Entry("LONG_CE", low - 0.1 * self.a, {"rvol": rv, "pullback": n})
            return None
        if down and n >= 2 and rv >= 1.0 and _bear(b) and prev is not None and b.close < prev.low:
            high = max(x.high for x in self.pull)
            self.pull = []
            if high >= e20 - 0.2 * self.a:
                return Entry("LONG_PE", high + 0.1 * self.a, {"rvol": rv, "pullback": n})
            return None
        against = (up and _bear(b)) or (down and _bull(b))
        self.pull = [*self.pull, b][-4:] if (up or down) and against and quiet else []
        return None


class StarReversal(VolumeLab):
    """Morning / evening star at a level: a strong candle, a small-bodied pause, then a
    strong opposite candle closing past the first one's middle, on above-normal volume."""

    family = "Morning/evening star at levels"

    def family_setup(self) -> None:
        self.hist: deque[Bar] = deque(maxlen=3)

    def rule(self, b: Bar, rv: float | None) -> Entry | None:
        self.hist.append(b)
        if len(self.hist) < 3 or rv is None or rv < 1.2 or self.a <= 0:
            return None
        one, two, three = self.hist
        strong = 0.6 * self.a
        small = _body(two) <= 0.35 * max(_body(one), 1e-9)
        tol = 0.3 * self.a
        lo, hi = min(one.low, two.low, three.low), max(one.high, two.high, three.high)
        lv = self.levels()

        def at_level(price: float) -> bool:
            return any(abs(price - x) <= tol for x in lv)

        half = (one.open + one.close) / 2
        star = _body(one) >= strong and small
        if star and _bear(one) and _bull(three) and three.close > half and at_level(lo):
            return Entry("LONG_CE", lo - 0.1 * self.a, {"rvol": rv})
        if star and _bull(one) and _bear(three) and three.close < half and at_level(hi):
            return Entry("LONG_PE", hi + 0.1 * self.a, {"rvol": rv})
        return None


class ValueAreaReentry(VolumeLab):
    """Market profile's '80% rule': the day opens outside yesterday's value area, then
    two candles close back inside it: price tends to cross the whole value area. Target:
    the far edge (VAL / VAH); stop beyond the near edge. One trade a day, until 13:30."""

    family = "Value-area 80% rule"

    def family_setup(self) -> None:
        self.inside = 0
        self.side: str | None = None
        self.done_date: dt.date | None = None

    def rule(self, b: Bar, rv: float | None) -> Entry | None:
        va, d = self.yday, to_ist(b.ts).date()
        if va is None or self.day is None or self.done_date == d or self.a <= 0:
            return None
        if self.day.minutes <= self.tf:  # first candle: where did the day open?
            self.inside = 0
            o = self.day.open
            self.side = "above" if o > va.vah else "below" if o < va.val else None
        if self.side is None or self.time(b).hour * 60 + self.time(b).minute > 13 * 60 + 30:
            return None
        self.inside = self.inside + 1 if va.val < b.close < va.vah else 0
        if self.inside < 2:
            return None
        self.done_date = d
        if self.side == "above":
            return Entry("LONG_PE", va.vah + 0.25 * self.a, {"vah": va.vah}, target=va.val)
        return Entry("LONG_CE", va.val - 0.25 * self.a, {"val": va.val}, target=va.vah)


class ValueAreaRejection(VolumeLab):
    """A test of yesterday's value-area edge that fails: the candle pokes through VAH
    (VAL) and closes back inside with a long wick, on above-normal volume. Target: the
    POC; stop beyond the wick."""

    family = "Value-area edge rejection"

    def rule(self, b: Bar, rv: float | None) -> Entry | None:
        va = self.yday
        if va is None or rv is None or rv < 1.2 or self.a <= 0:
            return None
        rng = b.high - b.low
        if rng < 0.5 * self.a:
            return None
        upper = b.high - max(b.open, b.close)
        lower = min(b.open, b.close) - b.low
        if b.high > va.vah > b.close > va.poc and upper >= 0.5 * rng:
            return Entry("LONG_PE", b.high + 0.1 * self.a, {"vah": va.vah}, target=va.poc)
        if b.low < va.val < b.close < va.poc and lower >= 0.5 * rng:
            return Entry("LONG_CE", b.low - 0.1 * self.a, {"val": va.val}, target=va.poc)
        return None


class VolumeBreakout(VolumeLab):
    """A wide-bodied candle (body >= 60% of its range) closes beyond yesterday's high/low
    or the 15-min opening range on >= `min_rvol` x volume: a breakout with participation.
    Stop at the candle's middle."""

    family = "Breakout with volume"

    def family_setup(self) -> None:
        self.min_rvol = float(self.ex.get("min_rvol", 2.0))

    def rule(self, b: Bar, rv: float | None) -> Entry | None:
        if rv is None or rv < self.min_rvol or self.day is None:
            return None
        rng = b.high - b.low
        if rng <= 0 or _body(b) < 0.6 * rng:
            return None
        ups = [
            x
            for x in (
                self.prior.high if self.prior else None,
                self.day.ranges.get(15, (None, None))[1],
            )
            if x is not None
        ]
        downs = [
            x
            for x in (
                self.prior.low if self.prior else None,
                self.day.ranges.get(15, (None, None))[0],
            )
            if x is not None
        ]
        mid = (b.high + b.low) / 2
        if _bull(b) and any(b.open <= x < b.close for x in ups):
            return Entry("LONG_CE", mid, {"rvol": rv})
        if _bear(b) and any(b.open >= x > b.close for x in downs):
            return Entry("LONG_PE", mid, {"rvol": rv})
        return None
