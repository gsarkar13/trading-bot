"""Next week's option candles recorded after the close (D154)."""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

from app.core.timeutil import IST
from app.data.bars import Bar
from app.research import day0_options as d0
from app.research import next_week_live as nw
from app.research import sync as sy

D = dt.date
EXP = [D(2026, 12, 9), D(2026, 12, 16), D(2026, 12, 23), D(2026, 12, 30)]
TODAY = D(2026, 12, 18)  # a Friday: current week 23 Dec, next week 30 Dec
DAYS = [
    D(2026, 12, d) for d in (8, 9, 10, 11, 12, 15, 16, 17, 18, 19) if D(2026, 12, d).weekday() < 5
]


def test_plan_fills_back_while_the_contract_still_trades() -> None:
    p = dict(nw.plan(TODAY, DAYS, EXP, stored=["2026-12-17"]))
    # 10-12 Dec: next week = 23 Dec (still trading) -> fetched; 9 Dec: next = 16 Dec (expired)
    assert p[D(2026, 12, 10)] == D(2026, 12, 23) and D(2026, 12, 9) not in p
    assert p[D(2026, 12, 16)] == D(2026, 12, 23)  # expiry day: current = 16 Dec, next = 23 Dec
    assert p[TODAY] == D(2026, 12, 30) and D(2026, 12, 17) not in p  # already stored
    assert nw.next_expiry(D(2026, 12, 11), EXP) == D(2026, 12, 23)


def minutes(day: dt.date, n: int = 375) -> list[dt.datetime]:
    t0 = dt.datetime.combine(day, dt.time(9, 15), IST).astimezone(dt.UTC)
    return [t0 + dt.timedelta(minutes=i) for i in range(n)]


def fake(day: dt.date, spot: float = 26010.0, swap: bool = False, n: int = 375) -> Any:
    """Index flat at `spot`; options priced by parity with a +30 point carry."""

    def candles(kind: str, exp: dt.date, k: int | None, ot: str | None, d: dt.date) -> list[Bar]:
        if d != day:
            return []
        out = []
        for ts in minutes(day, n):
            if kind == "INDEX":
                out.append(Bar(ts, spot, spot + 5, spot - 5, spot))
                continue
            assert k is not None
            intrinsic = (spot + 30 - k) if ot == "CE" else (k - spot - 30)
            if swap:
                intrinsic = -intrinsic
            p = max(5.0, 120 + intrinsic / 2)
            out.append(Bar(ts, p, p, p, p, 100, 5000))
        return out

    return candles


class Current:
    """This week's contract in the history: cheaper straddle than next week's."""

    def __init__(self, price: float) -> None:
        self.price = price

    def contract(self, exp: dt.date, strike: float, ot: str) -> dict[dt.datetime, Bar]:
        return {
            ts: Bar(ts, self.price, self.price, self.price, self.price) for ts in minutes(TODAY)
        }


def test_a_good_day_is_stored_and_read_back(tmp_path: Path) -> None:
    db = nw.connect(tmp_path / "live.db")
    res = nw.run(db, TODAY, [TODAY], EXP, fake(TODAY), current=Current(40.0), lookback=1)
    assert [(d.day, d.expiry, d.stored) for d in res.days] == [(TODAY, D(2026, 12, 30), True)]
    assert "stored" in res.line() and res.calls > 40
    db.close()
    store = d0.open_next(tmp_path / "live.db")
    assert store is not None
    ce = store.contract(D(2026, 12, 30), 26000, "CE")
    assert len(ce) == 375 and min(b.close for b in ce.values()) > 100
    far = store.contract(D(2026, 12, 30), 25000, "CE")  # 20 strikes away: outside ATM +/- 10
    assert far == {}
    # stored days are not fetched again
    db = nw.connect(tmp_path / "live.db")
    assert nw.run(db, TODAY, [TODAY], EXP, fake(TODAY), lookback=1).days == []


def test_bad_days_are_refused(tmp_path: Path) -> None:
    db = nw.connect(tmp_path / "live.db")
    short = nw.run(db, TODAY, [TODAY], EXP, fake(TODAY, n=100), lookback=1).days[0]
    assert not short.stored and "minutes" in short.why
    swapped = nw.run(db, TODAY, [TODAY], EXP, fake(TODAY, swap=True), lookback=1).days[0]
    assert not swapped.stored and "parity" in swapped.why
    cheap = nw.run(db, TODAY, [TODAY], EXP, fake(TODAY), current=Current(500.0), lookback=1)
    assert not cheap.days[0].stored and "this week" in cheap.days[0].why
    assert d0.stored_days(tmp_path / "live.db") == {}


def test_the_recorded_store_is_offered_to_the_laptop(tmp_path: Path) -> None:
    data = tmp_path / "data"
    (data / "sync").mkdir(parents=True)
    (data / "sync" / "options_next_live.db").write_bytes(b"x")
    assert "options_next_live.db" in sy.offered(data)
    from app.tools import sync_pull

    assert sync_pull.local_path("options_next_live.db") == Path("data") / "options_next_live.db"


def test_nextweek_record_skips_nse_holiday(monkeypatch: Any, capsys: Any) -> None:
    """D177: algo-nextweek exits 0 on NSE holidays without touching the vault or Flattrade."""
    import datetime as dt

    from app.core.timeutil import IST
    from app.research import option_fill as of
    from app.tools import nextweek_record as nr

    class FakeDateTime(dt.datetime):
        @classmethod
        def now(cls, tz: Any = None) -> FakeDateTime:
            return cls(2026, 12, 25, 16, 5, tzinfo=IST)

    monkeypatch.setattr(nr.dt, "datetime", FakeDateTime)
    monkeypatch.setattr(of, "holidays", lambda _p: {"2026-12-25"})
    assert nr.main([]) == 0
    assert "NSE holiday (2026-12-25)" in capsys.readouterr().out
