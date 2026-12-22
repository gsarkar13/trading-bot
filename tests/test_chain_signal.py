"""Option-chain paper strategies (D130): signals from recorded chain snapshots, and exits."""

from __future__ import annotations

import dataclasses
import datetime as dt

import pytest

from app.config.schema import (
    ChainSignalParams,
    ChainSkewCwriteCeOrParams,
    ChainSkewCwriteCeParams,
    ChainSkewResCeParams,
)
from app.core.timeutil import IST
from app.data.bars import Bar
from app.research.options import RISK_FREE, bs_price, years_to_expiry
from app.strategies import chain_features as cf
from app.strategies.base import MarketView, OpenPosition
from app.strategies.chain_features import ChainSeries, day_type
from app.strategies.chain_signal import (
    ChainSignal,
    ChainSkewCwriteCe,
    ChainSkewCwriteCeOr,
    ChainSkewResCe,
)
from app.strategies.oi import ChainPoint

DAY = dt.date(2026, 12, 9)  # Wednesday; expiry Tue 15 Dec -> 4 trading days -> Day1
SPOT = 20000.0


def utc(d: dt.date, h: int, m: int) -> dt.datetime:
    return dt.datetime.combine(d, dt.time(h, m), IST).astimezone(dt.UTC)


def point(at: dt.datetime, expiry: dt.date, put_vol: float, wall: int = 20250) -> ChainPoint:
    strikes = [int(SPOT) + 50 * k for k in range(-5, 6)]
    t = years_to_expiry(at, expiry)
    call_oi = {float(k): 1000 for k in strikes} | {float(wall): 9000}
    put_oi = {float(k): 1000 for k in strikes}
    call_px = {float(k): bs_price(SPOT, k, t, 0.14, RISK_FREE, True) for k in strikes}
    put_px = {float(k): bs_price(SPOT, k, t, put_vol, RISK_FREE, False) for k in strikes}
    return ChainPoint(at, SPOT, put_oi, call_oi, expiry, put_px, call_px)


def series(d: dt.date, expiry: dt.date, put_vol: float, wall: int = 20250) -> ChainSeries:
    return ChainSeries(
        [point(utc(d, 9, 16) + dt.timedelta(minutes=k), expiry, put_vol, wall) for k in range(360)]
    )


def views(days: list[dt.date], chain: ChainSeries | None, drift: float = 0.0) -> list[MarketView]:
    out = []
    for d in days:
        for j in range(375):
            ts = utc(d, 9, 15) + dt.timedelta(minutes=j)
            c = SPOT + drift * j + (5 if j % 2 else -5)
            b = Bar(ts, c, c + 6, c - 6, c)
            out.append(MarketView("NIFTY", ts + dt.timedelta(minutes=1), b, chain=chain))
    return out


WARM = [dt.date(2026, 12, 4), dt.date(2026, 12, 7), dt.date(2026, 12, 8)]


def run(plugin: ChainSignal, vs: list[MarketView]) -> list[tuple[dt.datetime, object]]:
    sigs = []
    for v in vs:
        for s in plugin.on_candle("1m", v):
            sigs.append((v.now, s))
            plugin.on_trade_opened(s)
    return sigs


def test_day_types_from_expiry() -> None:
    exp = dt.date(2026, 12, 15)
    names = [day_type(d, exp) for d in (DAY, DAY + dt.timedelta(1), dt.date(2026, 12, 11))]
    assert names == ["Day1", "Day2", "Day3"]
    assert day_type(dt.date(2026, 12, 14), exp) == "Day4" and day_type(exp, exp) == "Day0"


def test_signal_when_tags_hold_once_a_day() -> None:
    p = ChainSkewResCe(ChainSkewResCeParams(days=("Day1",)), "h")
    ch = series(DAY, dt.date(2026, 12, 15), put_vol=0.19)  # put skew ~5 points: skew_hi
    sigs = run(p, views(WARM, None) + views([DAY], ch))
    assert len(sigs) == 1
    at, s = sigs[0]
    assert at == utc(DAY, 9, 45)  # the first slot
    assert s.direction == "LONG_CE" and s.checklist["day_type"] == "Day1"  # type: ignore[attr-defined]
    assert {"res_hi", "skew_hi"} <= set(s.checklist["chain_tags"])  # type: ignore[attr-defined]
    risk = float(s.reference_price - s.stop_underlying)  # type: ignore[attr-defined]
    assert risk >= 10 and float(s.target_underlying) == pytest.approx(  # type: ignore[attr-defined]
        float(s.reference_price) + 3 * risk,
        abs=0.02,  # type: ignore[attr-defined]
    )


def test_no_signal_low_skew_wrong_day_or_expiry_day_or_no_chain() -> None:
    exp = dt.date(2026, 12, 15)
    flat = series(DAY, exp, put_vol=0.14)
    assert (
        run(
            ChainSkewResCe(ChainSkewResCeParams(days=("Day1",)), "h"),
            views(WARM, None) + views([DAY], flat),
        )
        == []
    )
    rich = series(DAY, exp, put_vol=0.19)
    assert (
        run(ChainSkewResCe(ChainSkewResCeParams(), "h"), views(WARM, None) + views([DAY], rich))
        == []
    )  # Day1 not in Day2..Day4
    on_expiry = series(exp, exp, put_vol=0.19)
    p = ChainSkewResCe(ChainSkewResCeParams(days=("Day1",)), "h")
    assert (
        run(p, views(WARM, None) + views([exp], on_expiry)) == []
    )  # Day0 is not in the allowed days
    assert (
        run(ChainSkewResCe(ChainSkewResCeParams(days=("Day1",)), "h"), views([*WARM, DAY], None))
        == []
    )


def _pos(entry: float, stop: float, opened: dt.datetime) -> OpenPosition:
    return OpenPosition("LONG_CE", entry, stop, None, entry - stop, opened)


def test_time_exit_and_swing_trail() -> None:
    timed = ChainSignal(ChainSignalParams(exit="time60"), "h")
    vs = views(WARM, None) + views([DAY], None, drift=1.0)
    for v in vs[: 3 * 375 + 40]:
        timed.on_candle("1m", v)
    opened = vs[3 * 375 + 30].now
    pos = _pos(vs[3 * 375 + 30].bar.close, vs[3 * 375 + 30].bar.close - 20, opened)
    acts = [timed.exit_logic(pos, v).action for v in vs[3 * 375 + 31 : 3 * 375 + 95]]
    assert acts.index("EXIT_STOP") == 59  # 60 minutes after entry

    sw = ChainSignal(ChainSignalParams(exit="swing"), "h")
    for v in vs[: 3 * 375 + 30]:
        sw.on_candle("1m", v)
    pos = _pos(vs[3 * 375 + 30].bar.close, vs[3 * 375 + 30].bar.close - 20, opened)
    trails = []
    for v in vs[3 * 375 + 31 : 3 * 375 + 200]:
        d = sw.exit_logic(pos, v)
        if d.action == "TRAIL":
            trails.append(float(d.new_stop_underlying))  # type: ignore[arg-type]
            pos = _pos(pos.entry_underlying, trails[-1], opened)
    assert trails and trails == sorted(trails)  # only ever raised, on a rising market
    assert trails[0] > vs[3 * 375 + 30].bar.close - 20


def test_two_lot_pair_book_and_breakeven() -> None:
    from app.config.schema import ChainCwrite2LotBookParams, ChainCwrite2LotTrailParams
    from app.strategies.chain_signal import ChainCwrite2LotBook, ChainCwrite2LotTrail

    book = ChainCwrite2LotBook(ChainCwrite2LotBookParams(when=("skew_hi",), days=("Day1",)), "h")
    trail = ChainCwrite2LotTrail(ChainCwrite2LotTrailParams(when=("skew_hi",), days=("Day1",)), "h")
    ch = series(DAY, dt.date(2026, 12, 15), put_vol=0.19)
    vs = views(WARM, None) + views([DAY], ch, drift=1.0)
    ((at_b, sb),) = run(book, vs)
    ((at_t, st),) = run(trail, vs)
    assert at_b == at_t  # the two lots open on the same signal
    r = float(sb.reference_price - sb.stop_underlying)  # type: ignore[attr-defined]
    assert float(sb.target_underlying) == pytest.approx(float(sb.reference_price) + 2 * r, abs=0.02)  # type: ignore[attr-defined]
    assert st.target_underlying is None  # type: ignore[attr-defined]
    # lot 2: at +2R the stop goes to the entry price
    entry = float(st.reference_price)  # type: ignore[attr-defined]
    pos = OpenPosition("LONG_CE", entry, entry - r, None, r, at_t)
    fresh = ChainCwrite2LotTrail(ChainCwrite2LotTrailParams(when=("skew_hi",), days=("Day1",)), "h")
    i0 = next(i for i, v in enumerate(vs) if v.now == at_t)
    for v in vs[:i0]:
        fresh.on_candle("1m", v)
    moves = []
    for v in vs[i0 : i0 + 200]:
        d = fresh.exit_logic(pos, v)
        if d.action == "TRAIL" and d.reason == "breakeven":
            moves.append((v.bar.high - entry, float(d.new_stop_underlying)))  # type: ignore[arg-type]
            pos = OpenPosition("LONG_CE", entry, float(d.new_stop_underlying), None, r, at_t)  # type: ignore[arg-type]
    assert moves and moves[0][0] >= 2 * r and moves[0][1] == pytest.approx(entry, abs=0.01)


def test_backtest_views_carry_next_weeks_chain_on_expiry_day() -> None:
    """D134: on the expiry day the strategies read the traded (next week's) chain, as live
    and as the study does, and still know the day is Day0."""
    from app.config.loader import REPO_ROOT
    from app.research.backtest import build_views
    from app.research.contracts import ExpiryCalendar, load_specs
    from app.research.dataset import UnderlyingData

    exp = dt.date(2026, 12, 15)
    nxt = dt.date(2026, 12, 22)
    bars = [v.bar for v in views([exp], None)]
    traded = [
        dataclasses.replace(
            point(utc(exp, 9, 16) + dt.timedelta(minutes=k), nxt, 0.19), expiry_day=True
        )
        for k in range(60)
    ]
    u = UnderlyingData("NIFTY", bars, {}, {}, [exp], traded)
    spec = load_specs(REPO_ROOT / "config" / "contracts.yaml")["NIFTY"]
    vs = build_views(u, ExpiryCalendar(spec, [exp]), 15, 2, 120)
    ch = vs[40][0].chain.at(vs[40][0].now)
    assert ch is not None and ch.expiry == nxt and ch.expiry_day
    assert cf.chain_day_type(exp, ch, frozenset()) == "Day0"


def test_chain_day_type_never_mistakes_expiry_day_for_day1() -> None:
    """Next week's chain is 4-5 trading days away on the expiry day: the flag (or 5+ days)
    keeps it Day0, so a strategy without Day0 never trades it (D134)."""
    tue, nxt = dt.date(2026, 12, 15), dt.date(2026, 12, 22)
    plain = cf.Chain(utc(tue, 10, 0), nxt, 26000.0)
    assert cf.chain_day_type(tue, plain, frozenset()) == "Day0"  # 5 trading days away
    holiday = frozenset({dt.date(2026, 12, 18)})
    assert cf.chain_day_type(tue, plain, holiday) == "Day1"  # 4 days: needs the flag
    flagged = cf.Chain(utc(tue, 10, 0), nxt, 26000.0, expiry_day=True)
    assert cf.chain_day_type(tue, flagged, holiday) == "Day0"
    wed = dt.date(2026, 12, 16)
    assert cf.chain_day_type(wed, cf.Chain(utc(wed, 10, 0), nxt, 26000.0), frozenset()) == "Day1"


# ---------------------------------------------------------------- D158 opening-range gate
def test_gate_is_off_by_default_for_every_existing_setup() -> None:
    """The gate must not change any setup that does not ask for it."""
    assert ChainSignalParams().min_opening_range_pct is None
    assert ChainSkewCwriteCeParams().min_opening_range_pct is None
    assert ChainSkewResCeParams().min_opening_range_pct is None
    p = ChainSkewResCe(ChainSkewResCeParams(), "h")
    assert p.opening_range_ok() is True  # true before any bar, since no gate is set


def test_gated_variant_skips_a_quiet_opening_range() -> None:
    """views() moves ~22 points on 20000 (0.11%), under the 0.45% gate."""
    ch = series(DAY, dt.date(2026, 12, 15), put_vol=0.19)
    vs = views(WARM, None) + views([DAY], ch)
    ungated = run(ChainSkewCwriteCe(ChainSkewCwriteCeParams(), "h"), vs)
    assert len(ungated) == 1  # the entry itself is good: cwrite_lo + skew_hi
    gated = run(ChainSkewCwriteCeOr(ChainSkewCwriteCeOrParams(), "h"), vs)
    assert gated == []  # ... but the day is too quiet


def test_gated_variant_trades_a_wide_opening_range() -> None:
    ch = series(DAY, dt.date(2026, 12, 15), put_vol=0.19)
    # drift 4 points a minute: the 09:15-09:44 range is ~138 points = 0.69% of the open
    vs = views(WARM, None) + views([DAY], ch, drift=4.0)
    p = ChainSkewCwriteCeOr(ChainSkewCwriteCeOrParams(), "h")
    sigs = run(p, vs)
    assert len(sigs) == 1
    at, s = sigs[0]
    # 10:00, not 09:45: `cwrite` needs the chain 30 minutes earlier and the series starts
    # at 09:16, so the first slot with a usable `prev` is 10:00.
    assert at == utc(DAY, 10, 0) and s.direction == "LONG_CE"  # type: ignore[attr-defined]
    assert p.or_open is not None
    assert (p.or_hi - p.or_lo) / p.or_open * 100 >= 0.45  # type: ignore[operator]


def test_gate_threshold_is_the_boundary() -> None:
    """A range exactly at the threshold trades; just under it does not."""
    p = ChainSkewCwriteCeOr(ChainSkewCwriteCeOrParams(min_opening_range_pct=1.0), "h")
    p.or_open, p.or_hi, p.or_lo = 20000.0, 20100.0, 19900.0  # 1.0% exactly
    p.or_from_open = True
    assert p.opening_range_ok() is True
    p.or_hi = 20099.0  # 0.995%
    assert p.opening_range_ok() is False


def test_gate_blocks_until_the_open_is_known() -> None:
    """A day whose first bars are missing is skipped, not traded blind."""
    p = ChainSkewCwriteCeOr(ChainSkewCwriteCeOrParams(), "h")
    assert p.opening_range_ok() is False  # no bars seen yet


def test_gated_variant_is_paper_only_and_not_cleared_for_real_money() -> None:
    from app.config.loader import load_config

    # trades on the PAPER and shadow books (its gate's record), not the test pilot's TEST
    # book: `paper_only` would have kept it from ever building a record
    assert ChainSkewCwriteCeOr.paper_only is False
    assert ChainSkewCwriteCe.paper_only is False
    cfg = load_config()
    assert "chain_skew_cwrite_ce_or" not in cfg.modes.live_strategies
    assert "chain_skew_cwrite_ce" in cfg.modes.live_strategies


def test_gated_variant_seed_row_is_paper_and_starts_on() -> None:
    """It must be switched on in PAPER to accumulate the 40 trades its gate needs."""
    from app.strategies.registry import code_status, get_plugin, seed_row

    assert get_plugin("chain_skew_cwrite_ce_or") is ChainSkewCwriteCeOr
    assert code_status("chain_skew_cwrite_ce_or").value == "implemented"
    row = seed_row("chain_skew_cwrite_ce_or")
    assert row is not None and row.stage.value == "paper"
    assert row.default_active is True


def test_gate_skips_a_day_whose_bars_begin_mid_session() -> None:
    """After a restart the gate must not judge the day on part of its range, even if that
    part happens to be wide."""
    p = ChainSkewCwriteCeOr(ChainSkewCwriteCeOrParams(), "h")
    late = utc(DAY, 11, 0)
    p._ingest(MarketView("NIFTY", late, Bar(late, 20000.0, 20200.0, 19800.0, 20000.0)))
    assert p.or_from_open is False
    assert p.opening_range_ok() is False  # 2% of one bar, still skipped
    # a day that does start at the open is judged normally
    q = ChainSkewCwriteCeOr(ChainSkewCwriteCeOrParams(), "h")
    at = utc(DAY, 9, 15)
    q._ingest(MarketView("NIFTY", at, Bar(at, 20000.0, 20100.0, 19950.0, 20000.0)))
    assert q.or_from_open is True and q.opening_range_ok() is True  # 0.75%
