"""Backtest Lab: indicators, every catalog strategy runs, verdicts, spreadsheet, service."""

from __future__ import annotations

import datetime as dt
import os
import random
from pathlib import Path
from typing import Any, ClassVar

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy import Engine

from app.api.auth import Auth, hash_password
from app.config.loader import load_config
from app.data.bars import Bar
from app.data.store import upsert_bars
from app.research.lab import ind
from app.research.lab.catalog import full_catalog
from app.research.lab.excel import write_report
from app.research.lab.runner import Metrics, StratResult, judge, run_lab
from app.services import lab_service
from app.services.lab_service import Jobs, create_lab_app, market_hours

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
T0 = dt.datetime(2026, 7, 1, 3, 45, tzinfo=dt.UTC)


def bars(closes: list[float], step: int = 5) -> list[Bar]:
    out, prev = [], closes[0]
    for i, c in enumerate(closes):
        out.append(
            Bar(T0 + dt.timedelta(minutes=step * i), prev, max(prev, c) + 1, min(prev, c) - 1, c)
        )
        prev = c
    return out


# ------------------------------------------------------------------ indicators
def test_rsi_extremes_and_balance() -> None:
    up = ind.RSI(14)
    for x in range(1, 40):
        up.update(float(x))
    assert up.value == 100.0
    zig = ind.RSI(14)
    for i in range(60):
        zig.update(100.0 + (1 if i % 2 else 0))
    assert zig.value == pytest.approx(50, abs=2)


def test_macd_bollinger_on_flat_and_trend() -> None:
    m, bb = ind.MACD(), ind.Bollinger(20, 2)
    for _ in range(60):
        m.update(100.0)
        bb.update(100.0)
    assert m.line == pytest.approx(0) and bb.width == 0 and bb.mid == 100
    for x in range(60):
        m.update(100.0 + x)
    assert m.line is not None and m.line > 0


def test_donchian_excludes_the_current_candle() -> None:
    dc = ind.Donchian(3)
    seen = []
    for b in bars([10, 12, 11, 30]):
        seen.append(dc.high)  # read before update: the 3 candles before this one
        dc.update(b)
    assert seen == [None, None, None, 13]  # 30's breakout is measured against highs 11, 13, 13


def test_supertrend_psar_flip_and_adx_strength() -> None:
    seq = [100 + i * 2.0 for i in range(60)] + [220 - i * 3.0 for i in range(60)]
    st, ps, adx = ind.Supertrend(10, 3), ind.PSAR(), ind.ADX(14)
    ups_st, ups_ps = [], []
    for b in bars(seq):
        st.update(b)
        ps.update(b)
        adx.update(b)
        ups_st.append(st.up)
        ups_ps.append(ps.up)
    assert ups_st[59] and not ups_st[-1] and ups_ps[59] and not ups_ps[-1]  # both flipped down
    assert adx.adx is not None and adx.adx > 40  # a strong trend
    flat, rnd = ind.ADX(14), random.Random(2)
    for b in bars([100 + rnd.gauss(0, 1) for _ in range(300)]):  # no trend at all
        flat.update(b)
    assert flat.adx is not None and flat.adx < 25


# ------------------------------------------------------------------ verdicts
def _res(oos: Metrics, ins: Metrics) -> StratResult:
    r = StratResult(full_catalog(load_config())[2], [], 0, __import__("collections").Counter())
    r.oos, r.is_ = oos, ins
    judge(r)
    return r


def test_verdicts() -> None:
    good = Metrics(
        trades=80, expectancy=300.0, profit_factor=1.5, win_rate=0.45, reward_risk=2.0, net=24000
    )
    assert _res(good, Metrics(trades=150, expectancy=200.0)).verdict == "Candidate"
    assert _res(good, Metrics(trades=150, expectancy=-50.0)).verdict == "Unstable"
    assert (
        _res(Metrics(trades=80, expectancy=-100.0), Metrics(trades=150, expectancy=150.0)).verdict
        == "Collapsed"
    )
    assert (
        _res(Metrics(trades=80, expectancy=-100.0), Metrics(trades=150, expectancy=-80.0)).verdict
        == "Reject"
    )
    few = _res(Metrics(trades=5, expectancy=900.0), Metrics(trades=150, expectancy=200.0))
    assert few.verdict == "Not enough trades" and few.score is None
    # a small sample is discounted against a large one with the same ₹/trade
    small = _res(Metrics(trades=20, expectancy=300.0, profit_factor=1.5), Metrics(expectancy=200.0))
    assert (small.score or 0) < (_res(good, Metrics(expectancy=200.0)).score or 0)


# ------------------------------------------------------------------ the whole catalog
@pytest.fixture
def history(migrated_engine: Engine) -> Engine:
    rnd = random.Random(3)
    idx, fut, vix = [], [], []
    px, d, n = 24000.0, dt.date(2026, 6, 1), 0
    while n < 50:
        if d.weekday() < 5:
            n += 1
            drift = rnd.gauss(0, 0.5)
            t0 = dt.datetime.combine(d, dt.time(9, 15), IST).astimezone(dt.UTC)
            px += rnd.gauss(0, 60)
            for i in range(375):
                o = px
                px += rnd.gauss(drift, 4)
                h, lo = max(o, px) + abs(rnd.gauss(0, 2.5)), min(o, px) - abs(rnd.gauss(0, 2.5))
                ts = t0 + dt.timedelta(minutes=i)
                idx.append(Bar(ts, o, h, lo, px))
                fut.append(Bar(ts, o, h, lo, px, int(rnd.uniform(3e3, 9e3))))
                vix.append(Bar(ts, 14, 14, 14, 14))
        d += dt.timedelta(days=1)
    upsert_bars(migrated_engine, "INDEX|NIFTY", "1m", "fyers_hist", idx)
    upsert_bars(migrated_engine, "FUTC|NIFTY", "1m", "fyers_hist", fut)
    upsert_bars(migrated_engine, "INDEX|INDIAVIX", "1m", "fyers_hist", vix)
    return migrated_engine


def test_every_strategy_runs_and_the_spreadsheet_has_all_sheets(
    history: Engine, tmp_path: Path
) -> None:
    cfg = load_config()
    cat = full_catalog(cfg)
    assert len(cat) >= 100 and len({c.id for c in cat}) == len(cat)
    seen: list[int] = []
    res, meta = run_lab(
        history, cfg, cat, dt.date(2026, 6, 1), dt.date(2026, 8, 31), lambda i, n, s: seen.append(i)
    )
    assert len(res) == len(cat) and seen[-1] == len(cat)
    traded = [r for r in res if r.all_.trades > 0]
    assert len(traded) >= 0.8 * len(cat)  # nearly every rule fires on 50 days of data
    for r in traded:
        assert r.verdict and r.all_.trades == r.is_.trades + r.oos.trades
        assert all(t.strategy_id == r.sdef.id or r.sdef.production for t in r.trades)
    assert meta["out_of_sample_from"] == "2026-08-01"
    p = write_report(tmp_path / "lab_test.xlsx", res, meta)
    wb = load_workbook(p, read_only=True)
    assert wb.sheetnames == [
        "Ranking",
        "Paper",
        "Read me",
        "Data",
        "Monthly",
        "Trades",
        "Strategies",
    ]
    rows = list(wb["Paper"].iter_rows(min_row=2, values_only=True))
    table = rows[: next(i for i, r in enumerate(rows) if not any(r))]
    assert len(table) == 11 and table[-1][0] == "baseline"  # 10 paper + PDH/PDL (D157)
    labels = {r[1]: r[2] for r in rows if len(r) > 2 and r[1]}
    together = meta["paper_combined"]
    assert together["strategies"] == 10 and together["trades"] > 0
    assert labels["Trades"] == together["trades"]
    assert labels["Net ₹ (after charges)"] == together["net"]
    paper_trades = sum(r.all_.trades for r in res if r.sdef.bucket == "paper")
    assert together["trades"] == paper_trades
    assert together["max_positions_at_once"] >= 1 and together["max_premium_at_once"] > 0
    head = next(wb["Ranking"].iter_rows(max_row=1, values_only=True))
    for col in (
        "Verdict",
        "Strategy",
        "Why",
        "Unseen trades",
        "Unseen trades/day",
        "Unseen win %",
        "Unseen reward:risk",
        "Unseen profit factor",
        "Unseen expectancy ₹/trade",
        "Unseen net ₹",
    ):
        assert col in head
    assert wb["Ranking"].max_row == len(cat) + 1


# ------------------------------------------------------------------ the service
class FakeProc:
    def __init__(self, *a: Any, **k: Any) -> None:
        self.args = a[0]

    def poll(self) -> None:
        return None


def test_market_hours() -> None:
    assert market_hours(dt.datetime(2026, 12, 3, 10, 0, tzinfo=IST))
    assert not market_hours(dt.datetime(2026, 12, 3, 16, 0, tzinfo=IST))
    assert not market_hours(dt.datetime(2026, 12, 5, 11, 0, tzinfo=IST))  # Saturday


def test_service_queues_in_market_hours_and_serves_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lab_service, "REPORTS", tmp_path)
    monkeypatch.setattr(lab_service, "STATUS", tmp_path / "status.json")
    started: list[FakeProc] = []
    monkeypatch.setattr(
        lab_service.subprocess,
        "Popen",
        lambda *a, **k: started.append(FakeProc(*a, **k)) or started[-1],
    )
    clock = [dt.datetime(2026, 12, 3, 11, 0, tzinfo=IST)]
    jobs = Jobs(lambda: clock[0])
    c = TestClient(create_lab_app(load_config(), Auth(hash_password("pw-1234567890")), jobs))
    assert c.get("/api/lab/catalog").status_code == 401
    assert c.post("/api/login", json={"password": "pw-1234567890"}).status_code == 403  # no X-Algo
    assert (
        c.post(
            "/api/login", json={"password": "pw-1234567890"}, headers={"X-Algo": "1"}
        ).status_code
        == 200
    )
    assert c.get("/api/me").json() == {"mode": "lab", "logged_in": True, "engine": False}
    ids = [x["id"] for x in c.get("/api/lab/catalog").json()]
    assert len(ids) >= 100
    r = c.post("/api/lab/run", json={"ids": [*ids[:3], "nope"]}, headers={"X-Algo": "1"}).json()
    assert r["state"] == "queued" and r["ids"] == ids[:3] and not started  # market hours: waits
    clock[0] = dt.datetime(2026, 12, 3, 15, 50, tzinfo=IST)
    jobs.tick()
    assert started and ",".join(ids[:3]) in started[0].args
    assert ("nice" in started[0].args) == (os.name != "nt")  # no `nice` on Windows
    assert c.post("/api/lab/run", json={"ids": ids[:1]}, headers={"X-Algo": "1"}).status_code == 409
    (tmp_path / "lab_x.json").write_text('{"file": "lab_x.xlsx", "top": []}', encoding="utf-8")
    (tmp_path / "lab_x.xlsx").write_bytes(b"PK")
    assert c.get("/api/lab/reports").json()[0]["file"] == "lab_x.xlsx"
    assert c.get("/api/lab/file/lab_x.xlsx").content == b"PK"
    assert c.get("/api/lab/file/..%2Fstatus.json").status_code == 404
    assert c.post("/api/lab/run", json={"ids": []}, headers={"X-Algo": "1"}).status_code == 400


def test_custom_strategies_run_and_fire(history: Engine) -> None:
    from app.research.lab.catalog import custom_defs

    cfg = load_config()
    defs = custom_defs()
    assert len(defs) == 24 and {d.bucket for d in defs} == {"custom"}
    assert sum("trader's best" in d.name for d in defs) == 6
    res, _meta = run_lab(
        history, cfg, defs, dt.date(2026, 6, 1), dt.date(2026, 8, 31), lambda i, n, s: None
    )
    fired = {r.sdef.id.rsplit("_r", 1)[0]: r.all_.trades for r in res if r.all_.trades}
    assert {"str_p01", "str_p02", "str_p03", "str_p04", "str_p09"} <= set(fired)
    for r in res:  # P01, P03 and P09 are long only; str_p02_pe buys puts only
        if r.sdef.id.startswith(("str_p01", "str_p03", "str_p09")):
            assert all(t.direction == "LONG_CE" for t in r.trades)
        if r.sdef.id.startswith("str_p02_pe"):
            assert all(t.direction == "LONG_PE" for t in r.trades)


class _AnyMinute:
    """Fake option candles: a price at every minute, moving with the minute."""

    def __init__(self, base: float) -> None:
        self.base = base

    def __contains__(self, k: object) -> bool:
        return isinstance(k, dt.datetime)

    def __len__(self) -> int:
        return 1

    def __getitem__(self, k: dt.datetime) -> Bar:
        p = self.base + (k.minute % 30)
        return Bar(k, p, p, p, p)

    def get(self, k: dt.datetime, default: Any = None) -> Bar:
        return self[k]


class _FakeOptions:
    def __init__(self, base: float, exps: list[dt.date]) -> None:
        self.base, self.exps = base, exps

    def first_day(self) -> dt.date:
        return dt.date(2026, 1, 1)

    def expiries(self) -> list[dt.date]:
        return self.exps

    def expiry_for(self, d: dt.date, nxt: bool) -> dt.date | None:
        future = [e for e in self.exps if e >= d]
        if not future:
            return None
        return future[1] if future[0] == d and nxt and len(future) > 1 else future[0]

    def atm_iv(self, at: dt.datetime) -> None:
        return None

    def contract(self, exp: dt.date, strike: float, ot: str) -> Any:
        return _AnyMinute(self.base)


def test_daycycle_runs_end_to_end(history: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.research import day0_options as d0
    from app.research.lab import daycycle as dc
    from app.research.lab import runner as R
    from app.research.lab.catalog import custom_defs

    exps = [dt.date(2026, 6, 2) + dt.timedelta(days=7 * i) for i in range(16)]
    near, nxt = _FakeOptions(100.0, exps), _FakeOptions(150.0, exps)
    monkeypatch.setattr(dc, "history_inputs", lambda cfg: R.HistoryInputs(near, None, None, None))
    monkeypatch.setattr(d0, "open_next", lambda path=None: nxt)
    monkeypatch.setattr(d0, "stored_days", lambda path=None: {})
    defs = [d for d in custom_defs() if d.id.endswith("_r2")]
    res = dc.run(history, load_config(), defs, dt.date(2026, 6, 1), dt.date(2026, 8, 31))
    assert len(res.tables) == len(defs)
    pr = res.meta["priced"]
    assert pr["current_priced"] == pr["next_priced"] > 0  # every trade on both contracts
    assert pr.get("current_no_real_prices", 0) == 0
    assert res.check.differ == 0  # the Lab priced the same current-week trades the same
    assert any(t.cell(dc.NXT, "CE").n or t.cell(dc.NXT, "PE").n for t in res.tables)
    assert {r["Weekday"] for r in res.coverage} <= {"Mon", "Tue", "Wed", "Thu", "Fri"}
    assert {r["Data"] for r in res.data_ranges} >= {"NIFTY index minutes"}
    # strict mode: the fake stores have no `days` table, so no day is complete
    strict = dc.run(
        history, load_config(), defs[:1], dt.date(2026, 6, 1), dt.date(2026, 8, 31), complete=True
    )
    assert strict.meta["complete_days"] == 0
    assert all(t.cell(dc.CUR, "CE").n == 0 for t in strict.tables)
    # the report's trade count is the kept signals; the all-days count is kept apart
    assert all(t.trades == 0 and t.all_trades > 0 for t in strict.tables)
    row = dc.summary_row(strict.tables[0])
    assert row["Index trades"] == 0 and row["Index trades, all days"] > 0


def test_daycycle_reads_expiry_day_chains_from_the_next_week_store(
    history: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex on PR #106: expiry days the next-week store holds get their chain from it."""
    from app.research import day0_options as d0
    from app.research import history_chain as hc
    from app.research.lab import daycycle as dc
    from app.research.lab import runner as R
    from app.research.lab.catalog import custom_defs

    class Chain:
        made: ClassVar[list[Any]] = []

        def __init__(self, *a: Any) -> None:
            Chain.made.append(a)
            self.closed = False

        def points(self, d: dt.date) -> list[Any]:
            return []

        def close(self) -> None:
            self.closed = True

        def __getattr__(self, name: str) -> Any:
            return lambda *a, **k: None

    exps = [dt.date(2026, 6, 2) + dt.timedelta(days=7 * i) for i in range(16)]
    old = Chain()
    hist = R.HistoryInputs(_FakeOptions(100.0, exps), None, old, None)
    monkeypatch.setattr(dc, "history_inputs", lambda cfg: hist)
    monkeypatch.setattr(d0, "open_next", lambda path=None: _FakeOptions(150.0, exps))
    monkeypatch.setattr(d0, "stored_days", lambda path=None: {})
    monkeypatch.setattr(hc, "HistoryChains", Chain)
    defs = [d for d in custom_defs() if d.id == "str_p02_r2"]
    dc.run(
        history,
        load_config(),
        defs,
        dt.date(2026, 6, 1),
        dt.date(2026, 6, 30),
    )
    from app.research import next_week_live as nw

    assert old.closed and Chain.made[-1][1][:2] == [d0.NEXT_PATH, nw.LIVE_PATH]


def test_noise_area_b_causal_entry_and_exits() -> None:
    from app.research.lab.base import LabParams
    from app.research.lab.catalog import noise_area_defs
    from app.research.lab.custom import NoiseAreaB
    from app.strategies.base import MarketView, OpenPosition

    defs = noise_area_defs()
    assert {d.id for d in defs} == {"noise_area_b_vwap", "noise_area_b_pure"}

    strat = NoiseAreaB("noise_area_b_pure", LabParams(tf=3, rr=2.0, use_vwap=False))
    start_day = dt.date(2026, 7, 1)
    prior_day: Bar | None = None
    # Feed 11 trading days so the 10-day sigma(t) warmup completes; day 12 tests entry + exits.
    for d_off in range(12):
        day = start_day + dt.timedelta(days=d_off)
        base_ts = dt.datetime.combine(day, dt.time(9, 15), IST).astimezone(dt.UTC)
        sigs: list[Any] = []
        mins = 30 if d_off == 11 else 60
        for m in range(mins):  # 09:15 .. 10:14 (stop at 09:45 on day 12)
            ts = base_ts + dt.timedelta(minutes=m)
            # Days 0..10 drift +0.1% so sigma ~ 0.001; day 11 jumps +0.5% at 09:42..09:44
            px = 25000.0 * (1.005 if (d_off == 11 and m >= 27) else 1.001 if m >= 20 else 1.0)
            bar = Bar(ts, px, px + 5.0, px - 5.0, px, 1000)
            fut = Bar(ts, px, px + 5.0, px - 5.0, px, 1000)
            view = MarketView(
                underlying="NIFTY",
                now=ts + dt.timedelta(minutes=1),
                bar=bar,
                futures_bar=fut,
                prior_day=prior_day,
                new_session=(m == 0),
            )
            sigs.extend(strat.on_candle("1m", view))
        if d_off < 11:
            assert sigs == []  # warmup incomplete or below band
        else:
            # 09:45 checkpoint fires LONG_CE with target_underlying=None and R in [20, 40]
            assert len(sigs) == 1
            s = sigs[0]
            assert s.direction == "LONG_CE" and s.target_underlying is None
            risk = float(s.reference_price - s.stop_underlying)
            assert 20.0 <= risk <= 40.0

            # Open position at 09:45; 10:15 checkpoint with flat price -> band exit
            opened = base_ts + dt.timedelta(minutes=30)
            pos = OpenPosition("LONG_CE", 25125.0, 25105.0, None, risk, opened)
            cp_ts = base_ts + dt.timedelta(minutes=59)  # closes at 10:15 IST
            cp_bar = Bar(cp_ts, 25010.0, 25015.0, 25005.0, 25010.0, 1000)
            dec = strat.exit_logic(
                pos,
                MarketView(
                    underlying="NIFTY",
                    now=cp_ts + dt.timedelta(minutes=1),
                    bar=cp_bar,
                    futures_bar=cp_bar,
                    prior_day=prior_day,
                ),
            )
            assert dec.action == "EXIT_STOP" and dec.reason == "noise_band_trail"

            # New position holding above band for 2 checkpoints without 0.75R MFE -> time_stop_2cp
            pos2 = OpenPosition(
                "LONG_CE", 25125.0, 25105.0, None, 30.0, opened + dt.timedelta(minutes=1)
            )
            for cp_min in (89, 119):  # 10:45 and 11:15 IST
                t_m = base_ts + dt.timedelta(minutes=cp_min)
                hi_bar = Bar(t_m, 25130.0, 25135.0, 25128.0, 25130.0, 1000)
                d2 = strat.exit_logic(
                    pos2,
                    MarketView(
                        underlying="NIFTY",
                        now=t_m + dt.timedelta(minutes=1),
                        bar=hi_bar,
                        futures_bar=hi_bar,
                        prior_day=prior_day,
                    ),
                )
            assert d2.action == "EXIT_STOP" and d2.reason == "time_stop_2cp"

        prior_day = Bar(base_ts, 25000.0, 25030.0, 24995.0, 25025.0, 1000)
