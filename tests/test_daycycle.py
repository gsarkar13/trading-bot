"""Day1-Day10 study (D152): day numbers, real-price legs, day plans chosen on older data."""

from __future__ import annotations

import datetime as dt
from typing import Any

from app.config.loader import REPO_ROOT, load_config
from app.core.timeutil import IST
from app.data.bars import Bar
from app.research.backtest import Pricer, Trade
from app.research.contracts import load_specs
from app.research.costs import ChargesTable
from app.research.lab import daycycle as dc

D = dt.date
# Tuesday expiries; 24 Feb 2026 is the last of February (monthly)
EXP = [D(2026, 2, 10), D(2026, 2, 17), D(2026, 2, 24), D(2026, 3, 3), D(2026, 3, 10)]
DAYS = [D(2026, 2, 4) + dt.timedelta(days=i) for i in range(40)]
DAYS = [d for d in DAYS if d.weekday() < 5 and d != D(2026, 2, 26)]  # a holiday Thursday


def at(d: dt.date, h: int, m: int) -> dt.datetime:
    return dt.datetime.combine(d, dt.time(h, m), IST).astimezone(dt.UTC)


def test_day_numbers_count_back_from_expiry() -> None:
    c = dc.DayCounter(DAYS)
    near, nxt = dc.contracts_for(D(2026, 2, 11), EXP) or (None, None)
    assert (near, nxt) == (D(2026, 2, 17), D(2026, 2, 24))
    assert 10 - c.between(D(2026, 2, 11), near) == 6  # Wednesday after an expiry: Day6
    assert 10 - c.between(D(2026, 2, 11), nxt) == 1  # ... and Day1 of next week's
    assert 10 - c.between(D(2026, 2, 17), D(2026, 2, 17)) == 10  # expiry day: Day10
    assert 10 - c.between(D(2026, 2, 17), D(2026, 2, 24)) == 5  # its next week: Day5
    # the holiday week (26 Feb) has no Day6: Wednesday 25 Feb is Day7
    assert 10 - c.between(D(2026, 2, 25), D(2026, 3, 3)) == 7
    assert dc.monthly_set(EXP) == {D(2026, 2, 24), D(2026, 3, 10)}
    assert dc.contracts_for(D(2026, 3, 4), EXP) is None  # no week after 10 Mar


class Store:
    def __init__(self, bars: dict[tuple[dt.date, str], dict[dt.datetime, Bar]]) -> None:
        self.bars = bars

    def contract(self, exp: dt.date, strike: float, ot: str) -> dict[dt.datetime, Bar]:
        return self.bars.get((exp, ot), {})


def trade(d: dt.date, direction: str = "LONG_CE") -> Trade:
    return Trade(
        "b",
        "s",
        "NIFTY",
        direction,
        at(d, 10, 0),
        at(d, 10, 0),
        25010.0,
        24990.0,
        None,
        20.0,
        {},
        "h",
        at(d, 11, 0),
        25040.0,
        "TARGET",
    )


def pricer() -> Pricer:
    cfg = load_config()
    specs = load_specs(REPO_ROOT / "config" / "contracts.yaml")
    charges = ChargesTable(REPO_ROOT / "config" / "charges.yaml")
    return Pricer(cfg, None, specs, {}, charges, object(), None, 0.25)  # type: ignore[arg-type]


def test_both_contracts_priced_from_real_candles_only() -> None:
    d = D(2026, 2, 11)
    t = trade(d)
    near = Store(
        {
            (D(2026, 2, 17), "CE"): {
                at(d, 10, 0): Bar(at(d, 10, 0), 100, 100, 100, 100),
                at(d, 11, 0): Bar(at(d, 11, 0), 120, 120, 120, 120),
            }
        }
    )
    nxt = Store({})  # next week's real candles missing that day: not tested
    missing: dict[str, int] = {
        "day_outside_1_10": 0,
        "near_no_real_prices": 0,
        "next_no_real_prices": 0,
    }
    out = dc.price_both(
        "s",
        [t],
        pricer(),
        near,
        [nxt],
        EXP,
        dc.monthly_set(EXP),
        dc.DayCounter(DAYS),
        D(2026, 2, 1),
        missing,
    )
    assert [(p.day, p.contract, p.side, p.oos) for p in out] == [(6, dc.NEAR, "CE", True)]
    assert missing["next_no_real_prices"] == 1
    lot = 65
    assert 0 < out[0].net < (120 - 100) * lot  # spread, slippage and charges come off


def P(day: int, side: str, net: float, oos: bool, sig: int, d: dt.date) -> dc.Priced:
    return dc.Priced(
        "s",
        at(d, 10, 0),
        day,
        side,
        dc.NEAR if day > 5 else dc.NEXT,
        D(2026, 3, 3),
        False,
        net,
        oos,
        sig,
    )


def test_day_plan_is_chosen_on_older_data_and_judged_unseen() -> None:
    old, new = D(2024, 1, 3), D(2026, 1, 7)
    rows: list[dc.Priced] = []
    sig = 0
    for i in range(12):  # Day7 calls win on older data; Day3 calls lose
        sig += 1
        rows.append(P(7, "CE", 500.0 if i % 3 else -300.0, False, sig, old + dt.timedelta(i)))
        sig += 1
        rows.append(P(3, "CE", -200.0, False, sig, old + dt.timedelta(i)))
    for i in range(20):  # unseen: Day7 keeps winning, Day3 would have won (not chosen)
        sig += 1
        rows.append(P(7, "CE", 400.0 if i % 4 else -200.0, True, sig, new + dt.timedelta(7 * i)))
        rows.append(P(2, "CE", 50.0, True, sig, new + dt.timedelta(7 * i)))  # same signal
        sig += 1
        rows.append(P(3, "CE", 900.0, True, sig, new + dt.timedelta(7 * i)))
    plan = dc.make_plan("s", "S", rows)
    assert plan.cells == [(7, dc.NEAR, "CE")]
    assert plan.oos.n == 20 and plan.verdict == "Candidate"  # one trade per signal
    c = plan.consistency
    assert c["weeks_traded"] == 20 and c["months_profitable"] == c["months_traded"]
    none = dc.make_plan("s", "S", [P(7, "PE", -1.0, False, i, old) for i in range(12)])
    assert none.verdict == "No day plan"


def test_plan_row_and_summary_are_plain_values(tmp_path: Any) -> None:
    rows = [P(8, "PE", 300.0, i >= 12, i, D(2025, 1, 1) + dt.timedelta(7 * i)) for i in range(40)]
    plan = dc.make_plan("s", "S", rows)
    res = dc.Result([plan], [], [], {"from": "x"})
    s = dc.summary(res)
    assert s["plans"][0]["Days (side)"] == "D8 PE" and s["verdicts"] == {"Candidate": 1}
    assert dc.cell_label(6, dc.NEXT, "CE") == "D6 CE (next week)"  # holiday-shortened week
    p = dc.write_excel(tmp_path / "d.xlsx", res)
    from openpyxl import load_workbook

    assert load_workbook(p).sheetnames == [
        "Plans",
        "Days (all strategies)",
        "Strategy x day",
        "Plan by year",
        "Read me",
    ]


def test_a_short_week_keeps_next_weeks_day6_apart() -> None:
    old = D(2024, 1, 3)
    rows = [P(6, "CE", 300.0, False, i, old) for i in range(12)]  # nearest contract
    rows += [
        dc.Priced(
            "s", at(old, 10, 0), 6, "CE", dc.NEXT, D(2024, 1, 9), False, -500.0, False, 100 + i
        )
        for i in range(12)
    ]  # next week's contract that is only 4 sessions away (holiday-moved expiry)
    plan = dc.make_plan("s", "S", rows)
    assert plan.cells == [(6, dc.NEAR, "CE")]  # the losing next-week Day6 is not mixed in
