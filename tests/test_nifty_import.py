"""Public NIFTY 1-minute history (D123): parsing and the check against the option history."""

from __future__ import annotations

import datetime as dt

from app.core.timeutil import IST
from app.research.dataset import SOURCES
from app.tools import nifty_import as ni


def epoch(h: int, m: int) -> int:
    return int(dt.datetime(2023, 1, 2, h, m, tzinfo=IST).timestamp())


CSV = (
    "Epoch,Timestamp,Open,High,Low,Close\n"
    f"{epoch(9, 15)},2023-01-02T09:15:00,18131.7,18150.15,18117.55,18141.35\n"
    f"{epoch(9, 16)},2023-01-02T09:16:00,18142.2,18145.7,18131.4,18135.65\n"
    f"{epoch(9, 0)},2023-01-02T09:00:00,1,1,1,1\n"  # pre-open: dropped
    f"{epoch(9, 17)},2023-01-02T09:17:00,10,9,11,10\n"  # broken: dropped
)


def test_parse_keeps_session_minutes_only() -> None:
    bars = ni.parse(CSV)
    assert [b.close for b in bars] == [18141.35, 18135.65]
    assert bars[0].ts == dt.datetime(2023, 1, 2, 3, 45, tzinfo=dt.UTC)


def test_check_against_option_history() -> None:
    bars = ni.parse(CSV)
    spot = {epoch(9, 15): 1814135, epoch(9, 16): 1813600}
    r = ni.check_against_options(bars, spot)
    assert r == {"shared": 2, "match": 0.5, "bias": -0.175}
    assert ni.check_against_options(bars, {})["match"] is None


def test_public_history_is_the_last_choice() -> None:
    # the public sets (NIFTY minutes here, India VIX days D145) come after every broker's
    assert SOURCES[-2:] == (ni.SOURCE, "public_hist") and SOURCES[0] == "fyers_hist"
    assert ni.url(2023).endswith(f"{ni.COMMIT}/1min/2023/NIFTY50_1min_2023.csv")


def test_days_are_checked_one_by_one() -> None:
    from app.data.bars import Bar

    def day_bars(day: int, n: int = 320) -> list[Bar]:
        t0 = dt.datetime(2025, 12, day, 9, 15, tzinfo=IST)
        return [Bar(t0 + dt.timedelta(minutes=i), 100, 101, 99, 100.0) for i in range(n)]

    bars = day_bars(1) + day_bars(2) + day_bars(3)
    spot = {int(b.ts.timestamp()): 10000 for b in bars if b.ts.day != 3}  # day 3 not covered
    for b in bars:
        if b.ts.day == 2 and b.ts.minute % 2:
            spot[int(b.ts.timestamp())] = 10200  # day 2: half the minutes differ
    keep, rep = ni.select_days(bars, spot)
    assert rep["ok"] == 1 and [d.day for d, _m in rep["bad"]] == [2] and rep["unchecked"] == 1
    assert {b.ts.day for b in keep} == {1}  # day 3 not kept: only 50% of checked days passed
