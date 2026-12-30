"""5-year Lab inputs (D145): public VIX days, the option-history chain, expiry days and
the options' volume standing in for futures volume."""

from __future__ import annotations

import datetime as dt
import gzip
import json
import sqlite3
from pathlib import Path

from app.core.timeutil import IST, to_ist
from app.data.bars import Bar
from app.research import dhan_options as dh
from app.research.history_chain import HistoryChains
from app.tools import vix_import as vi

MON = dt.date(2024, 1, 8)
THU = dt.date(2024, 1, 11)  # weekly expiry
NEXT = dt.date(2024, 1, 18)


def ist(d: dt.date, h: int, m: int) -> dt.datetime:
    return dt.datetime.combine(d, dt.time(h, m), IST)


# ------------------------------------------------------------------ India VIX (public)
def _encode(rows: list[tuple[dt.date, float, float, float, float]]) -> bytes:
    """The data set's layout: newest first, first value then differences to subtract."""
    rows = sorted(rows, reverse=True)
    vals = [
        [int(ist(d, 0, 0).timestamp() * 1000) for d, *_ in rows],
        *[[round(r[k] * 100) for r in rows] for k in range(1, 5)],
        [0 for _ in rows],
    ]
    cols = [[c[0]] + [c[i - 1] - c[i] for i in range(1, len(c))] for c in vals]
    return gzip.compress(json.dumps(cols).encode())


def test_vix_decode_check_and_only_missing_days() -> None:
    days = [MON + dt.timedelta(days=i) for i in range(5)]
    rows = [(d, 14.0 + i, 15.0 + i, 13.5 + i, 14.5 + i) for i, d in enumerate(days)]
    bars = vi.decode(_encode(rows))
    assert [to_ist(b.ts).date() for b in bars] == days  # oldest first
    assert (bars[2].open, bars[2].high, bars[2].low, bars[2].close) == (16.0, 17.0, 15.5, 16.5)
    assert to_ist(bars[0].ts).time() == dt.time(9, 15)
    # against the brokers' closes: 4 of 4 shared days within 0.5%, one off by 1 point
    broker = {days[0]: 14.5, days[1]: 15.52, days[2]: 16.5, days[3]: 18.5}
    chk = vi.check(bars, broker)
    assert chk["shared"] == 4 and chk["match"] == 0.75 and not chk["trusted"]  # < 200 days
    # a broker's day is never overwritten
    assert [to_ist(b.ts).date() for b in vi.missing(bars, set(broker))] == [days[4]]
    assert not vi.sha_ok(2021, b"other bytes") and not vi.sha_ok(1999, b"")


def test_vix_check_needs_enough_matching_days() -> None:
    bars = [
        Bar(ist(MON + dt.timedelta(days=i), 9, 15).astimezone(dt.UTC), 14, 15, 13, 14.0)
        for i in range(250)
    ]
    same = {to_ist(b.ts).date(): 14.03 for b in bars}  # within 0.05 points
    assert vi.check(bars, same)["trusted"]
    off = {to_ist(b.ts).date(): 14.5 for b in bars}
    assert not vi.check(bars, off)["trusted"]


# ------------------------------------------------------------------ chain from history
def _store(path: Path, day: dt.date, spot: float, minutes: int = 6, base_oi: int = 1000) -> None:
    db = sqlite3.connect(path)
    db.executescript(dh.SCHEMA)
    rows = []
    for m in range(minutes):
        ts = int(ist(day, 9, 15 + m).timestamp())
        for k in (21450, 21500, 21550):
            for ot in (0, 1):
                oi = base_oi + 100 * m + (k - 21450) + ot
                rows.append((k, ot, ts, 0, 0, 0, 10000 + k - 21000, 5, oi, None, round(spot * 100)))
    db.executemany("INSERT INTO bars VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)
    db.commit()
    db.close()


def test_history_chain_serves_the_traded_contract(tmp_path: Path) -> None:
    main, d0 = tmp_path / "options.db", tmp_path / "day0.db"
    _store(main, MON, 21500.0)
    hc = HistoryChains(main, None, [THU, NEXT])
    ch = hc.at(ist(MON, 9, 17))  # the minute 09:16 just closed
    assert ch is not None and ch.at == ist(MON, 9, 17) and ch.expiry == THU
    assert ch.spot == 21500.0 and not ch.expiry_day
    assert ch.calls[21500] == (1150.0, 105.0) and ch.puts[21500] == (1151.0, 105.0)
    assert hc.at(ist(MON, 9, 30)) is None  # 09:20 is the last minute: too old
    op = hc.opening(MON)
    assert op is not None and op.at == ist(MON, 9, 16)
    pts = hc.points(MON)
    assert len(pts) == 6 and pts[0].put_oi[21450.0] == 1001 and pts[0].expiry == THU
    # an expiry day without the Day0 store: no chain, so the chain strategies don't trade
    assert hc.contract(THU) is None and hc.at(ist(THU, 9, 17)) is None
    hc.close()
    # with it: next week's chain, flagged
    _store(d0, THU, 21600.0)
    with sqlite3.connect(d0) as c:
        c.execute(
            "INSERT INTO days(day, expiry) VALUES (?, ?)", (THU.isoformat(), NEXT.isoformat())
        )
    hc = HistoryChains(main, d0, [THU, NEXT])
    ch = hc.at(ist(THU, 9, 17))
    assert ch is not None and ch.expiry == NEXT and ch.expiry_day and ch.spot == 21600.0
    hc.close()


def test_backtest_views_take_chain_oi_and_volume_from_history(tmp_path: Path) -> None:
    from app.config.loader import REPO_ROOT
    from app.research.backtest import build_views
    from app.research.contracts import ExpiryCalendar, load_specs
    from app.research.dataset import UnderlyingData

    main = tmp_path / "options.db"
    _store(main, MON, 21500.0, minutes=30)
    tue = MON + dt.timedelta(days=1)
    bars = []
    for d in (MON, tue):
        for j in range(30):
            ts = ist(d, 9, 15 + j).astimezone(dt.UTC)
            bars.append(Bar(ts, 21500, 21505, 21495, 21500))
    fut = {b.ts: b for b in bars if to_ist(b.ts).date() == tue}  # futures only on Tuesday
    u = UnderlyingData("NIFTY", bars, fut, {}, [MON, tue], [])
    spec = load_specs(REPO_ROOT / "config" / "contracts.yaml")["NIFTY"]
    vol = {int(b.ts.timestamp()): 700.0 for b in bars if to_ist(b.ts).date() == MON}
    hc = HistoryChains(main, None, [THU, NEXT])
    vs = build_views(
        u, ExpiryCalendar(spec, [MON, tue]), 15, 1, 120, history_chain=hc, option_volume=vol
    )
    mon = [v for v, _ in vs if to_ist(v.bar.ts).date() == MON]
    t2 = [v for v, _ in vs if to_ist(v.bar.ts).date() == tue]
    assert all(v.futures_bar is None and v.option_volume == 700 for v in mon)
    assert t2[0].futures_bar is not None and t2[0].volume_series_reset  # source changed
    assert not mon[0].volume_series_reset
    # OI pulse over 15 minutes from the history: +100 per minute on each of 3 strikes
    p = mon[20].oi_pulse
    assert p is not None and p.put_oi_change == p.call_oi_change == 15 * 100 * 3
    assert mon[20].chain is hc and mon[20].chain.at(mon[20].now) is not None
    hc.close()


# ------------------------------------------------------------------ expiry days, volume
class _Dhan:
    def first_day(self) -> dt.date:
        return dt.date(2024, 1, 1)

    def expiries(self) -> list[dt.date]:
        return [THU, NEXT]


class _Day0:
    def __init__(self, path: Path) -> None:
        self.path = path


def test_expiry_days_need_next_weeks_prices(tmp_path: Path) -> None:
    from app.config.loader import REPO_ROOT, load_config
    from app.research.backtest import Pricer
    from app.research.costs import ChargesTable
    from app.research.dataset import Dataset

    cfg = load_config()
    assert cfg.contracts.nifty_expiry_day == "next_weekly"
    d0 = tmp_path / "day0.db"
    with sqlite3.connect(d0) as c:
        c.executescript(dh.SCHEMA)
        c.execute(
            "INSERT INTO days(day, expiry) VALUES (?, ?)", (THU.isoformat(), NEXT.isoformat())
        )
    ds = Dataset({}, [], {}, {}, {})
    charges = ChargesTable(REPO_ROOT / "config" / "charges.yaml")
    p = Pricer(cfg, ds, {}, {}, charges, _Dhan(), _Day0(d0), 0.28)
    assert not p.day0_blocked("NIFTY", MON)  # not an expiry day
    assert not p.day0_blocked("NIFTY", THU)  # next week's candles held
    assert p.day0_blocked("NIFTY", NEXT)  # an expiry day without them: not traded
    assert p.half_spread == 0.28
    plain = Pricer(cfg, ds, {}, {}, charges, _Dhan())
    assert not plain.day0_blocked("NIFTY", NEXT)  # without the Day0 store: as before


def test_live_strategy_1_uses_the_stand_in_only_without_futures() -> None:
    from app.config.loader import load_config
    from app.strategies.base import MarketView
    from app.strategies.ema200_hammer import Ema200HammerRvolOi

    cfg = load_config()
    s = Ema200HammerRvolOi(cfg.strategy_params("ema200_hammer_rvol_oi"), "h")
    b = Bar(ist(MON, 10, 0).astimezone(dt.UTC), 1, 1, 1, 1)
    f = Bar(b.ts, 1, 1, 1, 1, 900)
    assert s._volume(MarketView("NIFTY", b.ts, b, option_volume=55)) == 55
    assert s._volume(MarketView("NIFTY", b.ts, b, futures_bar=f, option_volume=55)) == 900
    assert s._volume(MarketView("NIFTY", b.ts, b)) is None  # live: no future, no volume


def test_lab_catalog_has_the_chain_strategies() -> None:
    from app.config.loader import load_config
    from app.research.lab.catalog import CHAIN_IDS, full_catalog

    cat = full_catalog(load_config())
    chain = [d for d in cat if d.bucket == "chain"]
    assert [d.id for d in chain] == list(CHAIN_IDS)
    assert len(cat) == 180  # + 24 custom (D150, D151); D157: 1 back to research; D158: +1; D182: +2
    assert all(d.make().id == d.id for d in chain)


def test_single_minute_reads_equal_whole_day_reads(tmp_path: Path) -> None:
    main = tmp_path / "options.db"
    _store(main, MON, 21500.0, minutes=20)
    one = HistoryChains(main, None, [THU, NEXT])  # minute by minute (the strategies)
    day = HistoryChains(main, None, [THU, NEXT])
    day.points(MON)  # whole day read first (the OI pulse)
    for h, m in ((9, 16), (9, 20), (9, 34), (9, 35), (9, 36), (9, 37)):
        a, b = one.at(ist(MON, h, m)), day.at(ist(MON, h, m))
        assert (a is None) == (b is None)
        if a is not None and b is not None:
            assert (a.at, a.calls, a.puts) == (b.at, b.calls, b.puts)
    assert one.opening(MON) == day.opening(MON)
    assert one.at(ist(MON, 9, 15)) is None  # nothing has closed yet
    one.close()
    day.close()


def test_volume_source_is_chosen_per_day_and_gaps_stay_unknown() -> None:
    """Codex on PR #96: no day mixes futures and options volume, and a minute the option
    history lacks is unknown (None), not 0."""
    from app.config.loader import REPO_ROOT
    from app.research.backtest import build_views
    from app.research.contracts import ExpiryCalendar, load_specs
    from app.research.dataset import UnderlyingData

    tue, wed = MON + dt.timedelta(days=1), MON + dt.timedelta(days=2)
    bars = [
        Bar(ist(d, 9, 15 + j).astimezone(dt.UTC), 21500, 21505, 21495, 21500)
        for d in (MON, tue, wed)
        for j in range(30)
    ]
    by_day = {d: [b for b in bars if to_ist(b.ts).date() == d] for d in (MON, tue, wed)}
    fut = {b.ts: b for b in by_day[MON][:10]}  # Monday: 10 of 30 minutes -> options day
    fut |= {b.ts: b for b in by_day[tue][:25]}  # Tuesday: 25 of 30 -> futures day
    vol = {int(b.ts.timestamp()): 700.0 for b in bars}
    del vol[int(by_day[MON][12].ts.timestamp())]  # one minute missing in the history
    u = UnderlyingData("NIFTY", bars, fut, {}, [MON, tue, wed], [])
    spec = load_specs(REPO_ROOT / "config" / "contracts.yaml")["NIFTY"]
    vs = [v for v, _ in build_views(u, ExpiryCalendar(spec, [MON]), 15, 1, 120, option_volume=vol)]
    mon, t2, w3 = vs[:30], vs[30:60], vs[60:]
    assert all(v.futures_bar is None for v in mon)  # its few futures candles left out
    assert mon[0].option_volume == 700 and mon[12].option_volume is None
    assert all(v.option_volume is None for v in t2)  # futures day: no stand-in at all
    assert t2[0].futures_bar is not None and t2[27].futures_bar is None
    assert t2[0].volume_series_reset and w3[0].volume_series_reset  # source changed
    assert all(v.option_volume == 700 for v in w3) and not mon[0].volume_series_reset


def test_lab_run_takes_an_unseen_start(monkeypatch: object) -> None:
    import pytest

    from app.tools import lab

    seen: dict[str, object] = {}

    def fake_run(*args: object) -> dict[str, object]:
        seen["args"] = args
        raise SystemExit(0)

    mp = pytest.MonkeyPatch()
    mp.setattr(lab, "run", fake_run)
    try:
        with pytest.raises(SystemExit):
            lab.main(
                ["run", "--ids", "chain", "--from", "2021-11-17", "--unseen-from", "2025-07-01"]
            )
    finally:
        mp.undo()
    assert seen["args"][-1] == dt.date(2025, 7, 1)  # type: ignore[index]


def test_expiry_day_chain_from_the_first_store_that_holds_it(tmp_path: Path) -> None:
    """Codex on PR #109: the recorded next-week store serves expiry days too."""
    main, imported, live = tmp_path / "o.db", tmp_path / "next.db", tmp_path / "live.db"
    _store(main, MON, 21500.0)
    _store(live, THU, 21700.0)
    with sqlite3.connect(live) as c:
        c.execute(
            "INSERT INTO days(day, expiry) VALUES (?, ?)", (THU.isoformat(), NEXT.isoformat())
        )
    hc = HistoryChains(main, [imported, live], [THU, NEXT])  # the imported file is missing
    ch = hc.at(ist(THU, 9, 17))
    assert ch is not None and ch.expiry == NEXT and ch.expiry_day and ch.spot == 21700.0
    assert hc.day0_held() == {THU: NEXT}
    hc.close()
