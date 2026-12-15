"""spread_check: the real ATM option spread from the per-second archive (D143)."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import pytest

from app.research.tickarchive import Row, day_path, write_sections
from app.tools import spread_check as sc

DAY = dt.date(2026, 12, 14)  # a Monday; weekly expiry the next day
EXP = dt.date(2026, 12, 15)
OLD = dt.date(2026, 12, 8)  # an expiry before the day: never used


def _sec(
    t: int, ltp: float, bid: float | None = None, ask: float | None = None, aq: int | None = None
) -> Row:
    p = round(ltp * 100)
    return {
        "t": t,
        "ltp": p,
        "hi": p,
        "lo": p,
        "bid": None if bid is None else round(bid * 100),
        "ask": None if ask is None else round(ask * 100),
        "bq": 500,
        "aq": aq,
        "vol": 0,
        "oi": 0,
    }


def _write(root: Path) -> None:
    t0 = 9 * 3600 + 30 * 60
    spot = [_sec(t0, 26010.0), _sec(t0 + 1800, 26040.0)]  # ATM 26000, then 26050 at 10:00
    k = f"OPT|NIFTY|{EXP.isoformat()}"
    sections = [
        ("INDEX|NIFTY", spot),
        # quoted once at 09:30 and never changed: the quote stands for every later minute
        (f"{k}|26000|CE", [_sec(t0, 150.0, 149.9, 150.1, 130)]),
        (f"{k}|26000|PE", [_sec(t0, 140.0, 139.8, 140.2, 30)]),
        (f"{k}|26050|CE", [_sec(t0, 125.0, 124.95, 125.05, 650)]),
        (f"{k}|26050|PE", [_sec(t0, 165.0, 0.0, 165.1, 65)]),  # empty bid: skipped
        (f"OPT|NIFTY|{OLD.isoformat()}|26000|CE", [_sec(t0, 1.0, 0.5, 5.0, 65)]),
    ]
    write_sections(day_path(root, "sec", DAY), sections)


def test_day_samples_reads_atm_quotes_of_the_next_expiry(tmp_path: Path) -> None:
    _write(tmp_path)
    s = sc.day_samples(tmp_path, DAY)
    assert s is not None
    assert s["expiry"] == EXP and not s["expiry_day"] and s["kind"] == "sec"
    rows = s["rows"]
    before = [r for r in rows if r[0] < 10 * 3600]  # 09:30-09:59: ATM 26000
    after = [r for r in rows if r[0] >= 10 * 3600]  # 10:00-14:59: ATM 26050, PE book empty
    assert len(before) == 2 * 30 and len(after) == 300
    assert {round(r[1], 3) for r in before} == {0.1, 0.2}
    assert {round(r[1], 3) for r in after} == {0.05}
    # a lot (65) at the best ask: the call (130) yes, the put (30) no
    assert sum(r[2] for r in before) == 30


def test_summary_and_round_trip() -> None:
    sm = sc.summary([0.05] * 6 + [0.1, 0.2, 0.5, 1.0], [True] * 8 + [False] * 2)
    assert sm["half_spread_median"] == 0.05
    assert sm["half_spread_p90"] == 1.0
    assert sm["lot_at_best_ask_pct"] == 80.0
    assert sc.round_trip(0.5, 0.05) == 71.5  # what the studies assume today


def test_missing_day_or_no_later_expiry(tmp_path: Path) -> None:
    assert sc.day_samples(tmp_path, DAY) is None
    write_sections(
        day_path(tmp_path, "sec", DAY),
        [
            ("INDEX|NIFTY", [_sec(9 * 3600 + 1800, 26000.0)]),
            (f"OPT|NIFTY|{OLD.isoformat()}|26000|CE", [_sec(9 * 3600 + 1800, 1.0, 0.9, 1.1)]),
        ],
    )
    assert sc.day_samples(tmp_path, DAY) is None


def test_mine_refuses_negative_half_spread() -> None:
    from app.tools.mine import main

    with pytest.raises(SystemExit) as e:
        main(["--half-spread", "-0.1"])
    assert e.value.code == 2
