"""Intraday-momentum study, in-the-money strikes and the Upstox probe (D136)."""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

import pytest

from app.core.timeutil import IST
from app.data.bars import Bar
from app.research.miner import data as md
from app.research.miner import momentum
from app.research.miner.events import Event, TfPoint
from app.research.miner.pricing import Pricer
from app.tools import upstox_probe as up


def day_bars(d: dt.date, closes: list[float]) -> list[Bar]:
    t0 = dt.datetime.combine(d, dt.time(9, 15), IST)
    return [Bar(t0 + dt.timedelta(minutes=j), c, c + 1, c - 1, c) for j, c in enumerate(closes)]


def test_momentum_features_use_only_the_past() -> None:
    d0, d1 = dt.date(2024, 1, 1), dt.date(2024, 1, 2)
    up_day = [100.0 + j * 0.1 for j in range(375)]
    data = md.build(day_bars(d0, [100.0] * 375) + day_bars(d1, up_day), [d1], {}, {})
    i = data.day_start[1] + 45  # 10:00
    f = momentum.slot_features(data, 1, i)
    assert f["first30"] == pytest.approx((up_day[29] / up_day[0] - 1) * 100)
    assert f["ret"] == pytest.approx((up_day[44] / up_day[0] - 1) * 100)  # minute before entry
    assert f["r30"] == pytest.approx((up_day[44] / up_day[14] - 1) * 100)
    later = list(up_day)
    later[45:] = [0.5] * 330  # whatever happens from the entry minute on
    data2 = md.build(day_bars(d0, [100.0] * 375) + day_bars(d1, later), [d1], {}, {})
    assert momentum.slot_features(data2, 1, i) == f


def test_momentum_events_call_and_put_each_slot() -> None:
    days = [dt.date(2024, 1, 1) + dt.timedelta(days=k) for k in range(12)]
    days = [d for d in days if d.weekday() < 5]
    bars: list[Bar] = []
    for n, d in enumerate(days):
        bars += day_bars(d, [100.0 + ((j + n) % 9) for j in range(375)])
    data = md.build(bars, [days[-1]], {}, {})
    trail = {
        di: [TfPoint(data.day_start[di] + 20, 99, 101, 100, 100, 100, 5.0)]
        for di in range(len(days))
    }
    evs, cuts = momentum.build_events(data, trail, days[-1])
    assert {"first30", "ret"} <= set(cuts)
    assert {e.pattern for e in evs} == {"mom_CE", "mom_PE"}
    assert all(e.entry_idx == e.signal + 1 and data.m.mod[e.entry_idx] >= 600 for e in evs)


def test_itm_strike_is_lower_for_calls_higher_for_puts() -> None:
    data = md.build(day_bars(dt.date(2024, 1, 1), [21012.0] * 375), [dt.date(2024, 1, 4)], {}, {})
    ce = Event(0, 15, "x", 1, 0, 9, 10, 21012.0, 21000.0, 5.0, (), (), 3)
    pe = Event(1, 15, "x", -1, 0, 9, 10, 21012.0, 21024.0, 5.0, (), (), 3)
    pr = Pricer(data, None, None, 0.5, "flattrade", None, itm=2)
    assert (pr.strike(ce), pr.strike(pe)) == (20900, 21100)
    atm = Pricer(data, None, None, 0.5, "flattrade")
    assert atm.strike(ce) == atm.strike(pe) == 21000


def test_probe_url_agreement_and_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    u = up.url("NSE_INDEX|Nifty 50", dt.date(2022, 1, 3), dt.date(2022, 1, 31))
    assert u.endswith("/NSE_INDEX%7CNifty%2050/minutes/1/2022-01-31/2022-01-03")
    agr = up.agreement({1: 100.0, 2: 101.0, 3: 99.0}, {1: 100.0, 2: 101.01, 4: 5.0})
    assert agr["minutes_compared"] == 2 and agr["identical"] == 1.0
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv(up.KEY, raising=False)
    got = up.token(ask=lambda p: "tok-123", read=lambda p: "y")
    assert got == "tok-123" and "ALGO_UPSTOX_TOKEN=tok-123" in Path(".env").read_text()
    assert up.token(ask=lambda p: "other", read=lambda p: "n") == "tok-123"  # saved one


def test_probe_reads_candles_and_errors() -> None:
    class R:
        def __init__(self, code: int, body: dict[str, Any]) -> None:
            self.status_code, self._b = code, body

        def json(self) -> dict[str, Any]:
            return self._b

    class C:
        def __init__(self, r: R) -> None:
            self.r = r
            self.headers: dict[str, str] = {}

        def get(self, url: str, headers: dict[str, str]) -> R:
            self.headers = headers
            return self.r

    ok = C(R(200, {"data": {"candles": [["2022-01-03T09:15:00+05:30", 1, 2, 0.5, 1.5, 10, 0]]}}))
    got = up.candles(ok, "t", "NSE_INDEX|Nifty 50", dt.date(2022, 1, 3), dt.date(2022, 1, 3))
    assert got["ok"] and got["candles"] == 1 and got["days"] == 1
    assert ok.headers["Authorization"] == "Bearer t"
    bad = C(R(401, {"errors": [{"message": "Invalid token"}]}))
    assert up.candles(bad, "t", "x", dt.date(2022, 1, 3), dt.date(2022, 1, 3)) == {
        "ok": False,
        "status": 401,
        "error": "Invalid token",
    }
