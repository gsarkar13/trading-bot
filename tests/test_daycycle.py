"""Weekday study (D152, D153): current vs next week's contract, calls and puts apart."""

from __future__ import annotations

import datetime as dt
from typing import Any

from app.config.loader import REPO_ROOT, load_config
from app.core.timeutil import IST
from app.data.bars import Bar
from app.research.backtest import Leg, Pricer, Trade
from app.research.contracts import load_specs
from app.research.costs import ChargesTable
from app.research.lab import daycycle as dc
from app.research.lab.catalog import StrategyDef

D = dt.date
# Tuesday expiries; 24 Feb 2026 is the last of February (monthly)
EXP = [D(2026, 2, 10), D(2026, 2, 17), D(2026, 2, 24), D(2026, 3, 3), D(2026, 3, 10)]
DAYS = [D(2026, 2, 4) + dt.timedelta(days=i) for i in range(40)]
DAYS = [d for d in DAYS if d.weekday() < 5 and d != D(2026, 2, 26)]  # a holiday Thursday


def at(d: dt.date, h: int, m: int) -> dt.datetime:
    return dt.datetime.combine(d, dt.time(h, m), IST).astimezone(dt.UTC)


def test_current_and_next_week_contracts() -> None:
    # the user's example: in the week of the 16 Dec expiry, current = 16 Dec, next = 23 Dec
    dec = [D(2026, 12, 9), D(2026, 12, 16), D(2026, 12, 23), D(2026, 12, 30)]
    assert dc.contracts_for(D(2026, 12, 11), dec) == (D(2026, 12, 16), D(2026, 12, 23))
    # on the expiry day itself: the expiring contract is the current week's
    assert dc.contracts_for(D(2026, 12, 16), dec) == (D(2026, 12, 16), D(2026, 12, 23))
    c = dc.DayCounter(DAYS)
    assert c.between(D(2026, 2, 11), D(2026, 2, 17)) == 4
    assert c.between(D(2026, 2, 17), D(2026, 2, 17)) == 0
    assert c.between(D(2026, 2, 25), D(2026, 3, 3)) == 3  # holiday Thursday skipped
    assert dc.monthly_set(EXP) == {D(2026, 2, 24), D(2026, 3, 10)}
    assert dc.contracts_for(D(2026, 3, 4), EXP) is None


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


def bars(d: dt.date, a: float, b: float) -> dict[dt.datetime, Bar]:
    return {
        at(d, 10, 0): Bar(at(d, 10, 0), a, a, a, a),
        at(d, 11, 0): Bar(at(d, 11, 0), b, b, b, b),
    }


def test_both_contracts_priced_from_real_candles_and_checked_against_the_lab() -> None:
    wed = D(2026, 2, 11)
    t = trade(wed)
    cur = Store({(D(2026, 2, 17), "CE"): bars(wed, 100, 120)})
    nxt = Store({(D(2026, 2, 24), "CE"): bars(wed, 150, 165)})
    pr = pricer()
    lab_net = dc.real_leg(pr, t, D(2026, 2, 17), cur, 50)
    assert lab_net is not None
    t.real = Leg(25000, D(2026, 2, 17), "CE", 65, 100, 120, None, 1, None, lab_net, 0, 0, 0)
    missing: dict[str, int] = {"cur_priced": 0, "next_priced": 0}
    chk = dc.Check()
    out = dc.price_both(
        "s", [t], pr, cur, [nxt], EXP, dc.monthly_set(EXP), dc.DayCounter(DAYS), missing, chk
    )
    got = {p.contract: p for p in out}
    assert got[dc.CUR].weekday == 2 and got[dc.CUR].dte == 4 and got[dc.CUR].side == "CE"
    assert got[dc.NXT].expiry == D(2026, 2, 24) and got[dc.NXT].monthly
    assert 0 < got[dc.CUR].net < 20 * 65 and 0 < got[dc.NXT].net < 15 * 65
    assert (chk.compared, chk.differ) == (1, 0)  # same price as the Lab's own
    t.real = Leg(25000, D(2026, 2, 17), "CE", 65, 100, 120, None, 1, None, 999.0, 0, 0, 0)
    chk2 = dc.Check()
    dc.price_both("s", [t], pr, cur, [Store({})], EXP, set(), dc.DayCounter(DAYS), missing, chk2)
    assert chk2.differ == 1 and missing["next_no_real_prices"] == 1


def P(d: dt.date, side: str, contract: str, net: float) -> dc.Priced:
    return dc.Priced("s", at(d, 10, 0), side, contract, D(2026, 3, 3), False, net, d.weekday(), 2)


def test_tables_split_weekday_contract_side_and_expiry_era(tmp_path: Any) -> None:
    mon_old, mon_new = D(2024, 1, 1), D(2026, 1, 5)
    rows = [
        P(mon_old, "PE", dc.CUR, 500.0),
        P(mon_new, "PE", dc.CUR, -100.0),
        P(mon_new, "CE", dc.NXT, 300.0),
        P(mon_new + dt.timedelta(1), "CE", dc.NXT, -50.0),
    ]
    sd = StrategyDef("s", "S", "f", "d", lambda: None, {}, False, "custom")  # type: ignore[arg-type,return-value]
    tab = dc.build_table(sd, 3, rows)
    assert tab.cell(dc.CUR, "PE", 0, "thu").exp == 500.0  # Thursday-expiry years
    assert tab.cell(dc.CUR, "PE", 0, "tue").exp == -100.0  # from Sep 2025
    assert tab.cell(dc.CUR, "PE").n == 2 and tab.cell(dc.NXT, "CE").exp == 125.0
    r = dc.summary_row(tab)
    assert r["Next CE ₹/trade"] == 125.0 and r["Cur PE ₹/trade"] == 200.0
    assert dc.summary_row(tab)["Next best day (tue)"] == "-"  # fewer than 5 trades a cell
    wd = dc.weekday_rows(tab)
    assert {(x["Contract"], x["Side"], x["Weekday"]) for x in wd} >= {
        ("current week", "PE", "Mon"),
        ("next week", "CE", "Tue"),
        ("next week", "CE", "All days"),
    }
    res = dc.Result([tab], dc.Check(3, 0), [], {"from": "x"})
    p = dc.write_excel(tmp_path / "d.xlsx", res)
    from openpyxl import load_workbook

    assert load_workbook(p).sheetnames == [
        "Summary",
        "By weekday",
        "By year",
        "Coverage",
        "Complete data",
        "Check",
        "Read me",
    ]
    js = dc.summary(res)
    assert js["strategies"][0]["id"] == "s"
    assert {r["Weekday"] for r in js["by_weekday"]} >= {"Mon", "Tue", "All days"}
    assert js["by_year"] and "Tue-era ₹/trade" in js["by_weekday"][0]


def test_complete_days_ranges_and_paired_trades() -> None:
    days = [D(2026, 2, 9), D(2026, 2, 10), D(2026, 2, 11), D(2026, 2, 12), D(2026, 2, 13)]
    full = dict.fromkeys(days, 375)
    cur = {d: ("2026-02-10" if d <= D(2026, 2, 10) else "2026-02-17", 375) for d in days}
    cur[D(2026, 2, 12)] = ("2026-02-17", 200)  # a short day in the 5-year history
    nxt = {
        D(2026, 2, 9): ("2026-02-17", 360),
        D(2026, 2, 10): ("2026-02-17", 360),
        D(2026, 2, 11): ("2026-02-24", 360),
        D(2026, 2, 12): ("2026-02-24", 360),
        D(2026, 2, 13): ("2026-02-17", 360),  # the wrong contract: not counted
    }
    st = dc.day_status(days, full, {}, lambda d: d != D(2026, 2, 9), cur, [nxt], EXP)
    assert st[D(2026, 2, 9)] == {
        "index": True,
        "vix": False,
        "current": True,
        "next": True,
        "futures": False,
    }
    assert not st[D(2026, 2, 12)]["current"] and not st[D(2026, 2, 13)]["next"]
    good = {d for d, s in st.items() if all(s[k] for k in ("index", "vix", "current", "next"))}
    assert good == {D(2026, 2, 10), D(2026, 2, 11)}
    assert dc.ranges(days, good) == [(D(2026, 2, 10), D(2026, 2, 11), 2)]
    rows = [
        dc.Priced(
            "s", at(D(2026, 2, 10), 10, 0), "CE", dc.CUR, D(2026, 2, 10), False, 1.0, 1, 0, 0
        ),
        dc.Priced(
            "s", at(D(2026, 2, 10), 10, 0), "CE", dc.NXT, D(2026, 2, 17), False, 2.0, 1, 5, 0
        ),
        dc.Priced(
            "s", at(D(2026, 2, 11), 10, 0), "PE", dc.CUR, D(2026, 2, 17), False, 3.0, 2, 4, 1
        ),
        dc.Priced(
            "s", at(D(2026, 2, 12), 10, 0), "PE", dc.CUR, D(2026, 2, 17), False, 4.0, 3, 3, 2
        ),
        dc.Priced(
            "s", at(D(2026, 2, 12), 10, 0), "PE", dc.NXT, D(2026, 2, 24), False, 5.0, 3, 8, 2
        ),
    ]
    kept = dc.complete_only(rows, st, ["index", "vix", "current", "next"])
    # signal 0: complete day, both contracts; 1: no next-week price; 2: incomplete day
    assert [(p.signal, p.contract) for p in kept] == [(0, dc.CUR), (0, dc.NXT)]
