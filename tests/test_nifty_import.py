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
    assert SOURCES[-1] == ni.SOURCE and SOURCES[0] == "fyers_hist"
    assert ni.url(2023).endswith(f"{ni.COMMIT}/1min/2023/NIFTY50_1min_2023.csv")
