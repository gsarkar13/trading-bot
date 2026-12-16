"""Combined chain score on paper (D144): study model -> live strategies, same numbers."""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
from pathlib import Path

import pytest

from app.config.schema import (
    CHAIN_CUTS,
    ChainScore2LotBookParams,
    ChainScore2LotTrailParams,
    ChainScoreParams,
)
from app.data.bars import Bar
from app.research.dataset import Dataset
from app.research.miner import score
from app.research.miner.events import Event
from app.strategies import chain_features as cf
from app.strategies.base import MarketView
from app.strategies.chain_signal import ChainScore2LotBook, ChainScore2LotTrail, ChainScoreCe
from tests.test_chain_signal import DAY, WARM, run, series, utc, views

EXP = dt.date(2026, 12, 15)


def _model(tmp: Path, weights: dict[str, float], cut10: float) -> Path:
    doc = score.model_doc(
        {(1, t): w for t, w in weights.items()} | {(-1, "skew_hi"): -9.0},
        {1: {5: cut10 + 2, 10: cut10, 20: cut10 - 2}, -1: {5: 9.0, 10: 8.0, 20: 7.0}},
        dict(CHAIN_CUTS),
        dt.date(2024, 6, 30),
    )
    p = tmp / "chain_score.json"
    p.write_text(json.dumps(doc), encoding="utf-8")
    return p


def _with_vix(vs: list[MarketView], vix: float | None) -> list[MarketView]:
    return [dataclasses.replace(v, vix_prior_close=vix) for v in vs]


W = {"skew_hi": 5.0, "Day1": 1.0, "vix_high": 2.0, "t_0945_1100": 0.5}


def test_shared_slot_and_vix_tags() -> None:
    assert [cf.slot_tag(m) for m in (585, 659, 660, 779, 780, 870)] == [
        "t_0945_1100",
        "t_0945_1100",
        "t_1100_1300",
        "t_1100_1300",
        "t_1300_1430",
        "t_1300_1430",
    ]
    assert [cf.vix_tag(v) for v in (None, 12.99, 13.0, 18.0, 18.01)] == [
        "vix_na",
        "vix_low",
        "vix_mid",
        "vix_mid",
        "vix_high",
    ]


def test_live_score_equals_study_score(tmp_path: Path) -> None:
    """The model file carries every weight; live adds them exactly as the study does."""
    w = {(1, "pcr_hi"): 0.1, (1, "skew_hi"): 0.2 / 3, (1, "Day1"): 0.3, (1, "vix_high"): 0.7}
    w |= {(-1, "pcr_hi"): 9.0}
    doc = score.model_doc(w, {1: {5: 1.0, 10: 0.8, 20: 0.5}}, {"pcr": (0.8, 0.9)}, DAY)
    p = tmp_path / "m.json"
    p.write_text(json.dumps(doc), encoding="utf-8")
    m = cf.load_score_model(p)
    e = Event(
        0,
        15,
        "chain_CE",
        1,
        0,
        0,
        1,
        100.0,
        90.0,
        10.0,
        ("pcr_hi", "res_lo"),
        ("skew_hi", "t_0945_1100", "vix_high"),
        4,  # Day1
    )
    assert cf.score_of(m.weights["CE"], score.tags_of(e)) == score.score(e, w)
    assert m.cuts["CE"] == {5: 1.0, 10: 0.8, 20: 0.5} and m.chain_cuts == {"pcr": (0.8, 0.9)}
    assert m.weights["PE"] == {"pcr_hi": 9.0} and len(m.sha) == 12


def test_bad_model_files_are_refused(tmp_path: Path) -> None:
    p = tmp_path / "m.json"
    for doc in ({"kind": "other", "version": 1}, {"kind": "chain_score", "version": 2}):
        p.write_text(json.dumps(doc), encoding="utf-8")
        with pytest.raises(ValueError):
            cf.load_score_model(p)
    p.write_text(json.dumps({"kind": "chain_score", "version": 1, "weights": {}}), "utf-8")
    with pytest.raises(ValueError):
        cf.load_score_model(p)


def test_signals_when_the_score_reaches_the_top_cut(tmp_path: Path) -> None:
    path = _model(tmp_path, W, cut10=7.0)
    rich = series(DAY, EXP, put_vol=0.19)  # skew_hi
    vs = views(WARM, None) + views([DAY], rich)
    p = ChainScoreCe(ChainScoreParams(model_file=str(path), top=10, exit="vwap"), "h")
    sigs = run(p, _with_vix(vs, 20.0))  # 5 + 1 + 2 + 0.5 = 8.5 >= 7
    assert len(sigs) == 1
    at, s = sigs[0]
    assert at == utc(DAY, 9, 45)
    ck = s.checklist  # type: ignore[attr-defined]
    assert ck["score"] == 8.5 and ck["score_cut"] == 7.0 and ck["score_top_pct"] == 10
    assert {"skew_hi", "Day1", "vix_high", "t_0945_1100"} <= set(ck["score_tags"])
    assert ck["model_sha"] == cf.load_score_model(path).sha
    # low VIX: 6.5 < 7 -> nothing; no skew: 3.5 -> nothing
    p2 = ChainScoreCe(ChainScoreParams(model_file=str(path), top=10, exit="vwap"), "h")
    assert run(p2, _with_vix(vs, 12.0)) == []
    flat = views(WARM, None) + views([DAY], series(DAY, EXP, put_vol=0.14))
    p3 = ChainScoreCe(ChainScoreParams(model_file=str(path), top=10, exit="vwap"), "h")
    assert run(p3, _with_vix(flat, 20.0)) == []


def test_no_model_no_signals(tmp_path: Path) -> None:
    rich = series(DAY, EXP, put_vol=0.19)
    vs = _with_vix(views(WARM, None) + views([DAY], rich), 20.0)
    p = ChainScoreCe(ChainScoreParams(model_file=str(tmp_path / "missing.json")), "h")
    assert run(p, vs) == [] and p.model() is None


def test_two_lot_pair_shares_the_entry(tmp_path: Path) -> None:
    path = _model(tmp_path, W, cut10=7.0)
    rich = series(DAY, EXP, put_vol=0.19)
    vs = _with_vix(views(WARM, None) + views([DAY], rich), 20.0)
    book = ChainScore2LotBook(ChainScore2LotBookParams(model_file=str(path), top=10), "h")
    trail = ChainScore2LotTrail(ChainScore2LotTrailParams(model_file=str(path), top=10), "h")
    (at_b, s_b), (at_t, s_t) = run(book, vs)[0], run(trail, vs)[0]
    assert at_b == at_t and s_b.stop_underlying == s_t.stop_underlying  # type: ignore[attr-defined]
    risk = float(s_b.reference_price - s_b.stop_underlying)  # type: ignore[attr-defined]
    target = float(s_b.target_underlying - s_b.reference_price)  # type: ignore[attr-defined]
    assert target == pytest.approx(2.0 * risk, abs=0.02)
    assert s_t.target_underlying is None  # type: ignore[attr-defined]
    assert ChainScore2LotTrailParams().breakeven_at_r == 2.0
    assert (ChainScoreParams().top, ChainScoreParams().exit) == (5, "atr")  # D148
    assert ChainScoreParams().days == ("Day0", "Day1", "Day2", "Day3", "Day4")


def _vbar(d: dt.date, h: int, m: int, c: float) -> Bar:
    return Bar(utc(d, h, m), c, c, c, c)


def test_vix_prior_close_daily_then_last_minute() -> None:
    d1, d2, d3 = dt.date(2026, 12, 8), dt.date(2026, 12, 9), dt.date(2026, 12, 10)
    daily = {d1: Bar(utc(d1, 9, 15), 14.0, 14.3, 14.0, 14.2)}
    minutes = [_vbar(d1, 15, 29, 14.1), _vbar(d2, 15, 28, 19.0), _vbar(d2, 15, 29, 19.5)]
    ds = Dataset({}, minutes, daily, {}, {})
    assert ds.vix_prior_close(d1) is None
    assert ds.vix_prior_close(d2) == 14.2  # the stored daily close
    assert ds.vix_prior_close(d3) == 19.5  # no daily candle yet: that day's last minute
    assert Dataset({}, [], {}, {}, {}).vix_prior_close(d3) is None


def test_backtest_views_carry_yesterdays_vix() -> None:
    from app.config.loader import REPO_ROOT
    from app.research.backtest import build_views
    from app.research.contracts import ExpiryCalendar, load_specs
    from app.research.dataset import UnderlyingData

    bars = [v.bar for v in views([DAY], None)]
    u = UnderlyingData("NIFTY", bars, {}, {}, [DAY], [])
    spec = load_specs(REPO_ROOT / "config" / "contracts.yaml")["NIFTY"]
    seen: list[dt.date] = []

    def prior(d: dt.date) -> float | None:
        seen.append(d)
        return 21.0

    vs = build_views(u, ExpiryCalendar(spec, [DAY]), 15, 2, 120, vix_prior=prior)
    assert {v.vix_prior_close for v, _ in vs} == {21.0} and seen == [DAY]


def test_committed_model_covers_every_tag_the_strategy_can_see() -> None:
    """config/models/chain_score.json (the study's own file) loads, and has a weight for
    every tag live trading can produce, so no tag silently counts as zero."""
    from app.config.loader import REPO_ROOT

    m = cf.load_score_model(REPO_ROOT / ChainScoreParams().model_file)
    feats = ("pcr", "dpcr", "cwrite", "pwrite", "res", "sup", "iv", "div", "skew", "used", "ret")
    assert set(m.chain_cuts) == set(feats)
    tags = {f"{n}_{b}" for n in feats for b in ("lo", "mid", "hi")}
    tags |= {"t_0945_1100", "t_1100_1300", "t_1300_1430"}
    tags |= {"vix_low", "vix_mid", "vix_high"}
    tags |= {f"Day{i}" for i in range(5)}
    # vix_na only exists while some fitted day had no VIX (none since D145/D148)
    for side in ("CE", "PE"):
        assert set(m.weights[side]) - {"vix_na"} == tags
    assert m.discovery_end == "2024-06-30" and set(m.cuts["CE"]) == {5, 10, 20}


def test_miner_tags_vix_with_the_live_rule() -> None:
    """Codex on PR #93: a day with VIX minutes but no daily candle must get the same VIX
    in the study as live (daily close, else that day's last minute), or the model's VIX
    weights are fitted on tags live trading never sees."""
    from app.research.miner import data as md

    d1, d2, d3 = dt.date(2026, 12, 8), dt.date(2026, 12, 9), dt.date(2026, 12, 10)
    daily = {d1: Bar(utc(d1, 9, 15), 14.0, 14.3, 14.0, 14.2)}
    minutes = [_vbar(d2, 15, 29, 19.5)]  # d2: minutes only
    ds = Dataset({}, minutes, daily, {}, {})
    bars = [v.bar for v in views([d2, d3], None)]
    data = md.build(bars, [EXP], {d1: 14.2}, {}, None, ds.vix_prior_close)
    assert data.vix_prev == [14.2, 19.5]  # live: d2 daily close of d1, d3 d2's last minute
    old = md.build(bars, [EXP], {d1: 14.2}, {})
    assert old.vix_prev == [14.2, 14.2]  # the stale value the study used to tag d3 with
