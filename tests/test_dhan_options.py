"""Free 5-year NIFTY option history and its Fyers check (D117)."""

from __future__ import annotations

import datetime as dt
import gzip
import io
import json
import tarfile
from pathlib import Path
from typing import Any

import pytest

from app.core.timeutil import IST
from app.data.bars import Bar
from app.research import dhan_options as dh
from app.tools import dhan_check

THU = dt.date(2023, 3, 2)  # a weekly expiry (Thursday)
FRI = dt.date(2023, 3, 3)


def epoch(d: dt.date, h: int, m: int) -> int:
    return int(dt.datetime(d.year, d.month, d.day, h, m, tzinfo=IST).timestamp())


def series(d: dt.date, strike: float, px: float, n: int = 375) -> dict[str, list[Any]]:
    ts = [epoch(d, 9, 15) + 60 * i for i in range(n)]
    return {
        "open": [px] * n,
        "high": [px + 1] * n,
        "low": [px - 1] * n,
        "close": [px] * n,
        "volume": [650] * n,
        "iv": [12.5] * n,
        "oi": [1000] * n,
        "strike": [strike] * n,
        "spot": [17441.3] * n,
        "timestamp": ts,
    }


def two_day_file(index: str = "NIFTY") -> dict[str, Any]:
    """Thu: the expiring weekly (small ATM premium at the close); Fri: next week's."""
    s: dict[str, Any] = {}
    for name, strike, px_thu, px_fri in (
        ("ATM_CALL", 17450.0, 5.0, 80.0),
        ("ATM_PUT", 17450.0, 9.0, 70.0),
        ("ATM+1_CALL", 17500.0, 1.0, 55.0),
    ):
        a, b = series(THU, strike, px_thu), series(FRI, strike, px_fri)
        s[name] = {k: a[k] + b[k] for k in a}
    s["ATM_CALL"]["close"][3] = 0  # a broken row is dropped
    return {"index": index, "from": "2023-03-02", "to": "2023-03-03", "series": s, "errors": {}}


def tar_bytes(files: dict[str, dict[str, Any]]) -> io.BytesIO:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name, d in files.items():
            raw = gzip.compress(json.dumps(d).encode())
            ti = tarfile.TarInfo(name)
            ti.size = len(raw)
            tf.addfile(ti, io.BytesIO(raw))
    buf.seek(0)
    return buf


@pytest.fixture
def store(tmp_path: Path) -> Any:
    db = dh.connect(tmp_path / "o.db")
    r = dh.import_tar(
        db,
        tar_bytes(
            {
                "rolling/NIFTY_2023-03-02.json.gz": two_day_file(),
                "rolling/SENSEX_2023-03-02.json.gz": two_day_file("SENSEX"),
            }
        ),
        "dhan_rolling_2023.tar",
    )
    assert r == {"files": 1, "rows": 3 * 750 - 1}  # SENSEX skipped, one broken row
    return db


def test_import_days_and_expiry_rule(store: Any) -> None:
    days = dict(store.execute("SELECT day, minutes FROM days").fetchall())
    assert days == {"2023-03-02": 375, "2023-03-03": 375}
    c = dh.assign_expiries(store, dh.rule_from_specs(store))
    assert c == {"fyers": 0, "rule": 2, "none": 0}
    exp = dict(store.execute("SELECT day, expiry FROM days").fetchall())
    assert exp == {"2023-03-02": "2023-03-02", "2023-03-03": "2023-03-09"}
    assert dh.expiry_day_sanity(store) == {"fits": 2, "odd": 0}  # Thu small, Fri large


def test_fyers_expiry_list_wins_over_the_rule(store: Any) -> None:
    store.executemany(
        "INSERT INTO expiries VALUES (?)", [("2023-03-01",), ("2023-03-02",), ("2023-03-08",)]
    )
    dh.assign_expiries(store, dh.rule_from_specs(store))
    rows = store.execute("SELECT day, expiry, expiry_src FROM days ORDER BY day").fetchall()
    assert rows == [("2023-03-02", "2023-03-02", "fyers"), ("2023-03-03", "2023-03-08", "fyers")]


def test_contract_reader(store: Any, tmp_path: Path) -> None:
    dh.assign_expiries(store, dh.rule_from_specs(store))
    store.close()
    rd = dh.DhanOptions(tmp_path / "o.db")
    bars = rd.contract(dt.date(2023, 3, 9), 17450, "CE")  # Friday's contract only
    assert len(bars) == 375
    first = min(bars)
    assert first == dt.datetime(2023, 3, 3, 9, 15, tzinfo=IST).astimezone(dt.UTC)
    b = bars[first]
    assert isinstance(b, Bar) and (b.open, b.close, b.volume, b.oi) == (80.0, 80.0, 650, 1000)
    assert len(rd.contract(dt.date(2023, 3, 2), 17450, "CE")) == 374  # broken row dropped
    assert rd.contract(dt.date(2023, 3, 9), 99999, "CE") == {}


def test_compare_tolerance_and_minute_stamp_shift() -> None:
    ours = {60 * i: 10000 + i for i in range(10)}
    same = dh.compare(ours, dict(ours))
    assert (same["both"], same["same_close"], same["close_ok"], same["shift"]) == (10, 10, 10, 0)
    near = dh.compare(ours, {t: c + 20 for t, c in ours.items()})  # Rs 0.20 on Rs 100: < 0.5%
    assert near["same_close"] == 0 and near["close_ok"] == 10 and near["max_diff"] == 0.2
    shifted = dh.compare(ours, {t + 60: c for t, c in ours.items()})  # stamped at minute end
    assert shifted["shift"] == -60 and shifted["close_ok"] == 10


def test_fyers_symbol_weekly_and_monthly() -> None:
    syms = [
        "NSE:NIFTY2330217400CE",
        "NSE:NIFTY2330217450PE",
        "NSE:NIFTY2330217450CE",
        "NSE:NIFTY23MAR17450CE",
    ]
    assert dh.fyers_symbol(syms, 17450, dh.CE) == "NSE:NIFTY2330217450CE"
    assert dh.fyers_symbol(syms, 17450, dh.PE) == "NSE:NIFTY2330217450PE"
    assert dh.fyers_symbol(["NSE:NIFTY23MAR17450CE"], 17450, dh.CE) == "NSE:NIFTY23MAR17450CE"
    assert dh.fyers_symbol(syms, 17500, dh.CE) is None
    assert dh.fyers_symbol(["NSE:NIFTY23D0717450CE"], 17450, dh.CE) == "NSE:NIFTY23D0717450CE"


def test_trust_needs_enough_contracts_years_and_agreement(store: Any) -> None:
    def add(e: str, k: int, both: int, ok: int) -> None:
        store.execute(
            "INSERT OR REPLACE INTO checks VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (e, k, 0, "S", "now", both, both, both, ok, ok, 0.1, None, ""),
        )

    for i in range(19):
        add(f"{2025 + i % 2}-01-{1 + i:02d}", 17000 + i, 300, 300)
    t = dh.trust_summary(store)
    assert not t["trusted"] and t["need"] == 1
    add("2024-06-01", 1, 300, 300)
    assert dh.trust_summary(store)["trusted"]
    for i in range(5):
        add(f"2025-02-{1 + i:02d}", 2 + i, 300, 150)  # five contracts half wrong
    t = dh.trust_summary(store)
    assert not t["trusted"] and t["match"] < dh.TRUST_MIN_MATCH


class FakeFyers:
    def __init__(self, closes: dict[int, int]) -> None:
        self.closes, self.calls = closes, []

    def expired_expiries(self, u: str, a: dt.date, b: dt.date) -> list[dt.date]:
        self.calls.append("expiries")
        return [dt.date(2023, 3, 2), dt.date(2023, 3, 9)]

    def expired_contracts(self, u: str, e: dt.date) -> list[str]:
        self.calls.append("contracts")
        return ["NSE:NIFTY2330917450CE", "NSE:NIFTY2330917450PE"]

    def expired_candles(self, sym: str, a: dt.date, b: dt.date) -> dict[str, Any]:
        self.calls.append(f"candles {sym} {a} {b}")
        return {
            "columns": ["timestamp", "open", "high", "low", "close", "volume", "open_interest"],
            "candles": [[t, 0, 0, 0, c / 100, 0, 0] for t, c in self.closes.items()],
        }


def test_check_one_counts_the_request_and_stores_the_result(store: Any) -> None:
    fy = FakeFyers({})
    dhan_check.fetch_expiries(store, fy)
    dh.assign_expiries(store, dh.rule_from_specs(store))
    ours = dh.our_closes(store, "2023-03-09", 17450, dh.CE)
    fy.closes = dict(ours)
    r = dhan_check.check_one(store, fy, "2023-03-09", 17450, dh.CE, "2026-12-12")
    assert r["symbol"] == "NSE:NIFTY2330917450CE" and r["both"] == 375 and r["close_ok"] == 375
    assert fy.calls[-1] == "candles NSE:NIFTY2330917450CE 2023-03-03 2023-03-03"
    assert dhan_check.used_today(store, "2026-12-12") == 1
    assert "100.0% agree" in dhan_check.line(r)
    bad = dhan_check.check_one(store, fy, "2023-03-08", 17450, dh.CE, "2026-12-12")
    assert bad["note"] == "not a Fyers expiry date"
    assert dhan_check.used_today(store, "2026-12-12") == 1  # no candle request was spent


def test_pick_contracts_spreads_over_years(store: Any) -> None:
    dh.assign_expiries(store, dh.rule_from_specs(store))
    picks = dh.pick_contracts(store, 5)
    assert {p[0] for p in picks} == {"2023-03-02", "2023-03-09"}  # only two expiries stored
    assert all(p[1] == 17450 for p in picks)  # ATM at 10:00
    recent = dh.pick_contracts(store, 5, since=dt.date(2023, 3, 5))
    assert recent and all(p[0] == "2023-03-09" for p in recent)
    assert dh.pick_contracts(store, 5, since=dt.date(2023, 3, 10)) == []  # older than Fyers serves


def test_lab_prices_from_the_history_when_trusted(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.research import backtest
    from tests import test_backtest_fills as fills

    entry, exit_ = fills.at(fills.WED, fills.ENTRY), fills.at(fills.WED, fills.ENTRY + 4)

    class Store:
        def contract(self, expiry: dt.date, strike: float, ot: str) -> dict[dt.datetime, Bar]:
            assert (expiry, strike, ot) == (dt.date(2026, 12, 1), 100, "CE")
            return {entry: Bar(entry, 50, 51, 49, 50), exit_: Bar(exit_, 60, 61, 59, 60)}

    monkeypatch.setattr(backtest, "_dhan_store", lambda cfg: Store())
    bars = fills.day_bars(fills.WED, {fills.ENTRY + 3: (100.0, 121.0, 99.5, 120.0)})
    r, pricer = fills.run(bars, {fills.at(fills.WED, fills.SIG): ("LONG_CE", 90.0, 120.0)})
    t = r.trades[0]
    assert t.real is not None and t.real.entry_premium > 50
    assert pricer.notes["option_prices_from_dhan_history"] == 1
    from app.research.lab.runner import leg_of, metrics, net_1lot

    assert leg_of(t) is t.real and net_1lot(t) == t.real.net_1lot
    assert metrics([t], 1).real_priced == 1


def test_store_is_off_unless_trusted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.config.loader import load_config
    from app.research import backtest

    cfg = load_config()
    monkeypatch.setattr(dh, "DB_PATH", tmp_path / "o.db")
    assert backtest._dhan_store(cfg) is None  # nothing imported
    dh.connect(tmp_path / "o.db").close()
    assert backtest._dhan_store(cfg) is None  # imported, not checked
    on = cfg.model_copy(update={"research": cfg.research.model_copy(update={"dhan_options": "on"})})
    assert isinstance(backtest._dhan_store(on), dh.DhanOptions)
