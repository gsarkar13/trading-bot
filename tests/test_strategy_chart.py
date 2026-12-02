"""Strategy charts replay the strategy's own indicators: they must agree with its signals."""

from __future__ import annotations

import datetime as dt

import pytest

from app.api.strategy_chart import strategy_chart
from app.config.schema import Ema200HammerParams, PdhPdlParams
from app.data.bars import Bar
from app.strategies.base import MarketView
from app.strategies.ema200_hammer import Ema200HammerRvolOi
from app.strategies.pdh_pdl import PdhPdlBreakout
from tests.helpers import ist
from tests.test_strategies import DAYS, hammer_after, run, trend_sessions

M = dt.timedelta(minutes=1)


def test_ema_hammer_chart_marks_the_bar_the_strategy_signals_on() -> None:
    bars = trend_sessions(DAYS, drift=0.1)
    p = Ema200HammerRvolOi(Ema200HammerParams(), "h")
    run(p, bars)
    h = hammer_after(p, bars[-1])
    [sig] = run(p, [h], fut_vol=lambda b: 5000)
    allb = [*bars, h]
    vol = {int(b.ts.timestamp()): 1000 for b in bars} | {int(h.ts.timestamp()): 5000}
    last_day = dt.datetime.combine(DAYS[-1], dt.time(9, 15), dt.timezone(dt.timedelta(hours=5.5)))
    out = strategy_chart(
        "ema200_hammer_rvol_oi",
        Ema200HammerParams(),
        allb,
        vol,
        last_day.astimezone(dt.UTC),
        1,
        signals=[{"at": h.ts, "direction": "LONG_CE", "outcome": "OPENED PAPER PAPER"}],
    )
    setups = [m for m in out["marks"] if m["text"] == "hammer ✓"]
    assert [m["time"] for m in setups] == [int(h.ts.timestamp())]  # exactly the signal bar
    now = out["now"]
    c = sig.checklist
    assert now["ema"] == pytest.approx(c["ema1m"], abs=0.01)
    assert now["atr"] == pytest.approx(c["atr14"], abs=0.01)
    assert now["rvol"] == pytest.approx(c["rvol"], abs=0.001)
    assert now["trend"] == c["trend_15m"] and now["setup"] is True
    assert out["hist"]["threshold"] == 2.0 and out["hist"]["points"][-1]["value"] == 5.0
    assert out["bars"][0]["time"] == int(last_day.timestamp())  # only the asked days shown
    assert any(m["text"].startswith("CE OPENED") for m in out["marks"])
    # 5-minute view: overlays at each bucket's last minute, markers at its start
    five = strategy_chart(
        "ema200_hammer_rvol_oi", Ema200HammerParams(), allb, vol, last_day.astimezone(dt.UTC), 5
    )
    assert len(five["bars"]) == 76  # 375 minutes + the hammer minute -> 76 buckets
    assert all(
        t % 300 == (int(last_day.timestamp()) % 300) for t in (b["time"] for b in five["bars"])
    )


def test_pdh_pdl_chart_levels_match_the_breakout_signal() -> None:
    d1, d2 = dt.date(2026, 6, 1), dt.date(2026, 6, 2)
    bars = [Bar(ist(d1, 9, 15) + i * M, 24000, 24100, 23900, 24000) for i in range(375)]
    closes = [24050.0] * 45 + [24090, 24110]
    t0 = ist(d2, 9, 15)
    day2 = [Bar(t0 + i * M, c - 1, c + 1, c - 2, c) for i, c in enumerate(closes)]
    p = PdhPdlBreakout(PdhPdlParams(), "b")
    sigs = []
    pd = Bar(ist(d1, 9, 15), 24000, 24100, 23900, 24000)
    for b in [*bars, *day2]:
        sigs += p.on_candle(
            "1m", MarketView("NIFTY", b.ts + M, b, prior_day=pd if b.ts >= t0 else None)
        )
    [s] = sigs
    out = strategy_chart(
        "pdh_pdl_breakout", PdhPdlParams(), [*bars, *day2], {}, t0.astimezone(dt.UTC), 1
    )
    names = {ln["name"]: ln["points"] for ln in out["lines"]}
    assert names["PDH"][-1]["value"] == 24100 and names["PDL"][-1]["value"] == 23900
    assert names["buy CE above"][-1]["value"] == pytest.approx(s.checklist["level"], abs=0.01)
    assert out["now"]["buffer"] == pytest.approx(s.checklist["buffer"], abs=0.01)


def test_unknown_strategy_is_refused() -> None:
    with pytest.raises(ValueError):
        strategy_chart("orb", object(), [], {}, ist(dt.date(2026, 6, 1), 9, 15), 1)  # type: ignore[arg-type]


def test_endpoint_reads_stored_candles(migrated_engine, tmp_path) -> None:  # type: ignore[no-untyped-def]
    from fastapi.testclient import TestClient

    from app.api.auth import Auth, hash_password
    from app.api.server import ApiContext, create_app
    from app.data.store import upsert_bars
    from tests.engine_harness import DAY, Harness, activate

    activate(migrated_engine)
    h = Harness(migrated_engine, tmp_path)
    prev = DAY - dt.timedelta(days=1)
    rows = [Bar(ist(prev, 9, 15) + i * M, 24000, 24100, 23900, 24000) for i in range(375)]
    rows += [Bar(ist(DAY, 9, 15) + i * M, 24050, 24060, 24040, 24050) for i in range(30)]
    upsert_bars(migrated_engine, "INDEX|NIFTY", "1m", "fyers_hist", rows)
    c = TestClient(
        create_app(
            ApiContext(
                h.cfg,
                migrated_engine,
                h.engine,
                Auth(hash_password("pw-1234567890"), tmp_path / "t"),
            )
        )
    )
    c.post("/api/login", json={"password": "pw-1234567890"})
    r = c.get("/api/strategy-chart?sid=pdh_pdl_breakout&u=NIFTY&tf=1&days=1")
    assert r.status_code == 200, r.text
    out = r.json()
    assert len(out["bars"]) == 30 and out["now"]["pdh"] == 24100
    assert c.get("/api/strategy-chart?sid=orb").status_code == 400
    assert c.get("/api/strategy-chart?sid=pdh_pdl_breakout&tf=7").status_code == 400
