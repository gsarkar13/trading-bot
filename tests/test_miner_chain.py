"""Option-chain study (D128): features, tags, events and timed exits."""

from __future__ import annotations

import datetime as dt

import pytest

from app.core.timeutil import IST
from app.data.bars import Bar
from app.research.miner import chain
from app.research.miner import data as md
from app.research.miner.events import Event, TfPoint
from app.research.miner.exits import simulate
from app.research.options import RISK_FREE, bs_price, years_to_expiry
from app.strategies.chain_features import Chain, features, tag

AT = dt.datetime(2024, 1, 3, 11, 0, tzinfo=IST)
EXP = dt.date(2024, 1, 4)


def priced(spot: float, strike: int, vol: float, call: bool) -> float:
    return bs_price(spot, strike, years_to_expiry(AT, EXP), vol, RISK_FREE, call)


def chain_of(
    spot: float,
    ce: dict[int, float],
    pe: dict[int, float],
    vol: float = 0.15,
    put_vol: float = 0.15,
) -> Chain:
    return Chain(
        AT,
        EXP,
        spot,
        {k: (oi, priced(spot, k, vol, True)) for k, oi in ce.items()},
        {k: (oi, priced(spot, k, put_vol, False)) for k, oi in pe.items()},
    )


def test_features_oi_pcr_support_resistance() -> None:
    strikes = range(19800, 20250, 50)
    prev = chain_of(20010, {k: 1000.0 for k in strikes}, {k: 1000.0 for k in strikes})
    ce = {k: 1000.0 for k in strikes} | {20100: 5000.0}  # call wall 90 points up
    pe = {k: 1000.0 for k in strikes} | {19950: 4000.0, 20000: 3000.0}  # put writing
    now = chain_of(20010, ce, pe)
    f = features(now, prev, prev)
    assert f["pcr"] == pytest.approx(sum(pe.values()) / sum(ce.values()))
    assert f["pwrite"] == pytest.approx((3000 + 4000 + 1000 - 3000) / 9000)
    assert f["res"] == pytest.approx(90 / 20010 * 100)
    assert f["sup"] == pytest.approx(60 / 20010 * 100)  # 19950 holds the most put OI below
    assert f["used"] == 0.0 and f["ret"] == 0.0


def test_iv_from_prices_and_skew() -> None:
    strikes = range(19700, 20350, 50)
    flat = chain_of(20000, {k: 1.0 for k in strikes}, {k: 1.0 for k in strikes}, 0.14, 0.14)
    rich_puts = chain_of(20000, {k: 1.0 for k in strikes}, {k: 1.0 for k in strikes}, 0.14, 0.18)
    f = features(rich_puts, flat, None)
    assert f["iv"] == pytest.approx(16.0, abs=0.05)  # (14 + 18) / 2, back from the prices
    assert f["skew"] == pytest.approx(4.0, abs=0.05)
    assert f["div"] == pytest.approx(2.0, abs=0.05)
    assert features(flat, None, None)["skew"] == pytest.approx(0.0, abs=0.01)


def test_band_is_atm_plus_minus_five() -> None:
    far = {k: 1.0 for k in range(19000, 21050, 50)}
    c = chain_of(20000, far | {20800: 99.0}, far)
    calls, _ = c.band()
    assert min(calls) == 19750 and max(calls) == 20250
    assert features(c, None, None)["pcr"] == pytest.approx(1.0)  # 20800 is outside the band


def test_tags_from_discovery_tertiles() -> None:
    cuts = chain.tertiles([float(x) for x in range(90)])
    assert cuts == (30.0, 60.0)
    assert [tag("pcr", x, cuts) for x in (5.0, 45.0, 75.0)] == ["pcr_lo", "pcr_mid", "pcr_hi"]
    assert chain.tertiles([1.0] * 10) is None


def test_build_events_call_and_put_per_slot_no_look_ahead() -> None:
    days = [dt.date(2024, 1, 1) + dt.timedelta(days=j) for j in range(60)]
    days = [d for d in days if d.weekday() < 5]
    bars = []
    for d in days:
        for j in range(375):
            t = dt.datetime.combine(d, dt.time((555 + j) // 60, (555 + j) % 60), IST)
            c = 20000 + (j % 17)
            bars.append(Bar(t.astimezone(dt.UTC), c, c + 1, c - 1, c))
    data = md.build(bars, [days[-1]], {}, {})
    snaps = {}
    for di in range(len(days)):
        for mod in {chain.OPEN_MOD} | {s - 1 for s in chain.SLOTS} | {s - 31 for s in chain.SLOTS}:
            k = 1000.0 + di * 10 + mod
            snaps[(di, mod)] = chain_of(20000, {20000: k, 20050: k}, {20000: k * 1.1, 19950: k})
    trail = {di: [TfPoint(data.day_start[di] + 10, 0, 0, 0, 0, 0, 20.0)] for di in range(len(days))}
    evs, cuts = chain.build_events(data, snaps, trail, days[20])
    assert "pcr" in cuts
    assert len(evs) == 2 * len(days) * len(chain.SLOTS)
    for e in evs:
        assert data.m.mod[e.entry_idx] in chain.SLOTS and e.signal == e.entry_idx - 1
        assert e.risk == pytest.approx(20.0)
        assert e.pattern == ("chain_CE" if e.direction > 0 else "chain_PE")
    assert any(loc.startswith("pcr_") for loc in evs[0].locations)


def test_timed_exit() -> None:
    d = dt.date(2024, 1, 2)
    bars = [
        Bar(
            dt.datetime.combine(d, dt.time((555 + j) // 60, (555 + j) % 60), IST).astimezone(
                dt.UTC
            ),
            100,
            100.5,
            99.5,
            100,
        )
        for j in range(375)
    ]
    data = md.build(bars, [d], {}, {})
    e = Event(0, 15, "chain_CE", 1, 0, 39, 40, 100.0, 80.0, 20.0, (), (), 0)
    o = simulate(e, data, [], "time30")
    assert o.legs[0].why == "time" and o.legs[0].idx == 70


def test_load_snaps_reads_next_weeks_chain_on_expiry_day(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """D134: on an expiry day the chain comes from the Day0 store (next week's contract);
    without it that day has no chain at all, so no entries."""
    from app.research import dhan_options as dh

    d = dt.date(2024, 1, 4)  # an expiry day
    nxt = dt.date(2024, 1, 11)
    bars = [
        Bar(
            dt.datetime.combine(d, dt.time(9, 15), IST) + dt.timedelta(minutes=j),
            21000,
            21000,
            21000,
            21000,
        )
        for j in range(375)
    ]
    data = md.build(bars, [d, nxt], {}, {})
    assert data.expiry[0] == d
    main, d0 = tmp_path / "main.db", tmp_path / "day0.db"
    for path, oi, expiry in ((main, 111, d), (d0, 999, nxt)):
        db = dh.connect(path)
        db.execute(
            "INSERT INTO days (day, expiry) VALUES (?, ?)", (d.isoformat(), expiry.isoformat())
        )
        for m in (555, 584, 599):
            ts = dh.ist_epoch(d, dt.time(m // 60, m % 60))
            for ot in (0, 1):
                db.execute(
                    "INSERT INTO bars (strike, ot, ts, o, h, l, c, v, oi, iv, spot) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (21000, ot, ts, 5000, 5000, 5000, 5000, 1, oi, None, 2100000),
                )
        db.commit()
        db.close()
    got = chain.load_snaps(main, data, d0)
    ch = got[(0, 584)]
    assert ch.expiry == nxt and ch.calls[21000][0] == 999  # next week's, not the expiring one
    assert chain.load_snaps(main, data, tmp_path / "missing.db") == {}
    assert chain.load_snaps(main, data) == {}


def test_volatility_study_events_and_realised_vol() -> None:
    """D135: realised volatility from past days only; call, put and straddle at each slot,
    tagged by IV against realised volatility; straddle legs carry no effective stop."""
    import math

    from app.research.miner import vol

    days = [dt.date(2024, 1, 1) + dt.timedelta(days=j) for j in range(40)]
    days = [d for d in days if d.weekday() < 5][:25]
    bars = []
    for n, d in enumerate(days):
        for j in range(375):
            px = 21000 + (j % 2) * (5 + n)  # wider swings on later days
            bars.append(
                Bar(
                    dt.datetime.combine(d, dt.time(9, 15), IST) + dt.timedelta(minutes=j),
                    px,
                    px,
                    px,
                    px,
                )
            )
    data = md.build(bars, [days[-1]], {}, {})
    sq = vol.day_sumsq(data)
    assert vol.realised(sq, 3, 5) is None  # not enough past days
    r5 = vol.realised(sq, 10, 5)
    s = sum(x for x, _ in sq[5:10]) / sum(k for _, k in sq[5:10])
    assert r5 == pytest.approx(math.sqrt(s * vol.YEAR_MIN) * 100)
    snaps = {}
    for di, d in enumerate(data.days):
        for mm in {
            chain.OPEN_MOD,
            *(x - 1 for x in chain.SLOTS),
            *(x - 1 - chain.LOOKBACK for x in chain.SLOTS),
        }:
            at = dt.datetime.combine(d, dt.time(mm // 60, mm % 60), IST)
            exp = days[-1]
            yrs = max(
                (dt.datetime.combine(exp, dt.time(15, 30), IST) - at).total_seconds() / 31536000,
                1e-4,
            )
            px = {k: bs_price(21000, k, yrs, 0.14, RISK_FREE, True) for k in (20950, 21000, 21050)}
            pp = {k: bs_price(21000, k, yrs, 0.14, RISK_FREE, False) for k in (20950, 21000, 21050)}
            snaps[(di, mm)] = Chain(
                at,
                exp,
                21000.0,
                {k: (1.0, v) for k, v in px.items()},
                {k: (1.0, v) for k, v in pp.items()},
            )
    trail = {
        di: [TfPoint(data.day_start[di] + 30, 20990, 21010, 21000, 21000, 21000, 12.0)]
        for di in range(len(data.days))
    }
    evs, cuts = vol.build_events(data, snaps, trail, data.days[-1])
    assert {"vrp5", "vrp20", "vrpt"} <= set(cuts)
    kinds = {e.pattern for e in evs}
    assert kinds == {"vol_CE", "vol_PE", vol.STRADDLE}
    for e in evs:
        assert e.entry_idx == e.signal + 1  # enters after the chain minute, no look-ahead
    st = next(e for e in evs if e.pattern == vol.STRADDLE)
    assert st.direction == 0  # shuffled only with straddles in the luck check (Codex on PR #81)
    ce, pe = vol.straddle_legs(st)
    assert (ce.direction, pe.direction) == (1, -1)
    assert ce.stop < st.entry - 1e5 and pe.stop > st.entry + 1e5


def test_combined_score_fits_on_discovery_only() -> None:
    """D142: tag weights and cut-offs come from discovery entries only; later outcomes
    change nothing; each entry gets the s_topQ tags its score reaches."""
    from app.research.miner import score

    days = [dt.date(2024, 1, 1) + dt.timedelta(days=k) for k in range(20)]
    data = md.MinerData(
        md.Minute(), days, [0] * 20, [0] * 20, [3] * 20, [None] * 20, [None] * 20, [None] * 20
    )
    evs, ys = [], []
    for di in range(20):
        for k in range(10):
            good = k < 3
            evs.append(
                Event(len(evs), 15, "chain_CE", 1, di, 0, 1, 100.0, 90.0, 5.0,
                      ("pcr_hi" if good else "pcr_lo",), ("t_0945_1100",), 3)
            )  # fmt: skip
            ys.append(10.0 if good else -2.0)
    end = days[9]
    w, cuts = score.fit(evs, ys, data, end)
    assert w[(1, "pcr_hi")] > 0 > w[(1, "pcr_lo")]
    later = [y if data.days[e.day] <= end else -999.0 for e, y in zip(evs, ys, strict=True)]
    assert score.fit(evs, later, data, end) == (w, cuts)  # validation/test never used
    sc_good = score.score(evs[0], w)
    assert sc_good >= cuts[1][20] and score.score(evs[5], w) < cuts[1][20]
