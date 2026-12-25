"""Per-second market archive (D115)."""

from __future__ import annotations

import datetime as dt
import gzip
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import Engine
from sqlalchemy.orm import Session

from app.adapters.base import TickData
from app.core.timeutil import IST
from app.core.types import InstrumentKey, OptionType
from app.research.tickarchive import (
    RAW_COLS,
    SEC_COLS,
    SectionDecoder,
    SectionEncoder,
    day_path,
    delete_day,
    iter_file,
    read_day,
    stored_days,
    write_sections,
)
from app.services.archive import (
    PAUSE_FILE,
    ArchiveRecorder,
    SecondBook,
    export_missing_raw,
    finalize_day,
    front_future,
    option_window,
)

DAY = dt.date(2026, 12, 11)
NIFTY = InstrumentKey.index("NIFTY")


def ist(h: int, m: int, s: int = 0, us: int = 0) -> dt.datetime:
    return dt.datetime(2026, 12, 11, h, m, s, us, tzinfo=IST).astimezone(dt.UTC)


def tick(key: InstrumentKey, at: dt.datetime, ltp: str, **kw: Any) -> TickData:
    return TickData(key=key, exchange_ts=at, received_ts=at, ltp=Decimal(ltp), **kw)


# ------------------------------------------------------------------ codec
def test_codec_round_trip_with_missing_values() -> None:
    rows = [
        {
            "t": 33300,
            "ltp": 2593135,
            "hi": 2593200,
            "lo": 2593100,
            "bid": None,
            "ask": None,
            "bq": None,
            "aq": None,
            "vol": None,
            "oi": None,
        },
        {
            "t": 33301,
            "ltp": 2593135,
            "hi": 2593135,
            "lo": 2593135,
            "bid": 2593100,
            "ask": 2593150,
            "bq": 650,
            "aq": 1300,
            "vol": 1000,
            "oi": 5,
        },
        {
            "t": 33303,
            "ltp": 2592990,
            "hi": 2593000,
            "lo": 2592990,
            "bid": 2592985,
            "ask": 2592995,
            "bq": 0,
            "aq": 65,
            "vol": 1000,
            "oi": 5,
        },
    ]
    enc, dec = SectionEncoder(SEC_COLS), SectionDecoder(SEC_COLS)
    lines = [enc.line(r) for r in rows]
    assert lines[2].startswith("2,-145,")  # differences, not full values
    assert [dec.row(x) for x in lines] == rows


def test_day_file_sections_merge_and_sort(tmp_path: Path) -> None:
    p = day_path(tmp_path, "raw", DAY)
    r = {"lag": 400, "bid": None, "ask": None, "bq": None, "aq": None, "vol": None, "oi": None}
    write_sections(
        p,
        [
            ("INDEX|NIFTY", [{"ms": 5000, "ltp": 100, **r}, {"ms": 6000, "ltp": 105, **r}]),
            ("INDEX|VIX", [{"ms": 5000, "ltp": 1300, **r}]),
            ("INDEX|NIFTY", [{"ms": 1000, "ltp": 90, **r}]),  # a restart: a second section
        ],
        "raw",
    )
    got = read_day(tmp_path, DAY, "raw")
    assert [x["ms"] for x in got["INDEX|NIFTY"]] == [1000, 5000, 6000]
    assert [x["ltp"] for x in got["INDEX|NIFTY"]] == [90, 100, 105]
    only = list(iter_file(p, "raw", {"INDEX|VIX"}))
    assert only == [("INDEX|VIX", {"ms": 5000, "ltp": 1300, **r})]
    assert len(RAW_COLS) == 9
    assert stored_days(tmp_path) == [(DAY, "raw", p)]
    assert delete_day(tmp_path, DAY) > 0 and not p.exists()


# ------------------------------------------------------------------ seconds
def test_second_book_keeps_last_price_and_the_seconds_range() -> None:
    b = SecondBook()
    b.add(tick(NIFTY, ist(9, 15, 0, 100_000), "25930.10"))
    b.add(tick(NIFTY, ist(9, 15, 0, 400_000), "25932.00"))
    b.add(tick(NIFTY, ist(9, 15, 0, 900_000), "25931.00"))
    assert b.drain() == []  # the second is still open
    b.add(tick(NIFTY, ist(9, 15, 2), "25933.00"))  # next second closes the last one
    ((k, r),) = b.drain()
    assert k == "INDEX|NIFTY"
    assert (r["t"], r["ltp"], r["hi"], r["lo"]) == (33300, 2593100, 2593200, 2593010)
    b.close_before(33303)
    ((_, r2),) = b.drain()
    assert (r2["t"], r2["hi"], r2["lo"]) == (33302, 2593300, 2593300)
    assert b.price("INDEX|NIFTY") == 25933.0


# ------------------------------------------------------------------ contracts
def master() -> list[InstrumentKey]:
    out = [
        InstrumentKey.future("NIFTY", dt.date(2026, 12, 29)),
        InstrumentKey.future("NIFTY", dt.date(2027, 1, 26)),
    ]
    for e in (dt.date(2026, 12, 15), dt.date(2026, 12, 22), dt.date(2026, 12, 29)):
        for s in range(25000, 27001, 50):
            for ot in (OptionType.CE, OptionType.PE):
                out.append(InstrumentKey.option("NIFTY", e, s, ot))
    return out


def test_option_window_follows_the_price() -> None:
    w = option_window(master(), "NIFTY", DAY, 25931.0, 2, 10)
    assert len(w) == 2 * 21 * 2
    assert {k.expiry for k in w} == {dt.date(2026, 12, 15), dt.date(2026, 12, 22)}
    strikes = sorted({int(k.strike or 0) for k in w})
    assert strikes[0] == 25450 and strikes[-1] == 26450  # ATM 25950 +/- 10 strikes


def test_front_future_rolls_near_expiry() -> None:
    assert front_future(master(), "NIFTY", DAY) == InstrumentKey.future(
        "NIFTY", dt.date(2026, 12, 29)
    )
    assert front_future(master(), "NIFTY", dt.date(2026, 12, 28)) == InstrumentKey.future(
        "NIFTY", dt.date(2027, 1, 26)
    )
    assert front_future(master(), "BANKNIFTY", DAY) is None


# ------------------------------------------------------------------ the recorder
class Clock:
    def __init__(self, t: dt.datetime) -> None:
        self.t = t

    def __call__(self) -> dt.datetime:
        return self.t


def test_recorder_records_seconds_adds_options_and_pauses(tmp_path: Path) -> None:
    clock = Clock(ist(8, 59, 50))
    subs: list[list[str]] = []
    unsubs: list[list[str]] = []
    rec = ArchiveRecorder(
        tmp_path,
        DAY,
        master(),
        lambda keys: subs.append([k.canonical for k in keys]),
        lambda keys: unsubs.append([k.canonical for k in keys]),
        underlyings=("NIFTY",),
        stop=dt.time(9, 2, 30),
        now=clock,
        pid=4242,
    )
    n = [0]

    def sleep(_s: float) -> None:  # each pass: the feed delivers one tick, 1 s goes by
        i = n[0]
        n[0] += 1
        if i < 140:
            px = "25931.00" if i % 2 else "25930.00"
            rec.on_tick(tick(NIFTY, clock.t, px))  # as the feed thread would
        if i == 50:
            assert (tmp_path / "archive.pid").read_text() == "4242"
            (tmp_path / PAUSE_FILE).write_text("test", "utf-8")
        if i == 60:
            (tmp_path / PAUSE_FILE).unlink()
        clock.t += dt.timedelta(seconds=1)

    rec.sleep = sleep
    stats = rec.run()
    assert not (tmp_path / "archive.pid").exists()
    assert subs[0] == ["INDEX|NIFTY", "INDEX|INDIAVIX", "FUT|NIFTY|2026-12-29"]  # at 09:00
    assert len(subs[1]) == 2 * 21 * 2  # the options, once the index has a price
    assert len(unsubs[0]) == 3 + 84  # paused: everything the archive added is dropped
    assert stats.pauses == [["09:00:41", "09:00:51"]]
    assert len(rec.subscribed) == 3 + 84  # resubscribed after the pause
    info = finalize_day(tmp_path, DAY)  # as the 15:50 job does, from stats.json
    assert info["files"] >= 1 and not (tmp_path / "live" / DAY.isoformat()).exists()
    rows = read_day(tmp_path, DAY)["INDEX|NIFTY"]
    assert rows[0]["t"] == 32400  # nothing before 09:00
    assert len(rows) == 130 - 10  # one row per second with a tick; none while paused
    assert info["rows"] == len(rows) and info["pauses"] == [["09:00:41", "09:00:51"]]
    with gzip.open(day_path(tmp_path, "sec", DAY), "rt") as f:
        assert f.readline() == "#INDEX|NIFTY\n"


def test_recorder_errors_never_stop_it(tmp_path: Path) -> None:
    clock = Clock(ist(9, 0))
    calls = [0]

    def bad(_keys: Any) -> None:
        calls[0] += 1
        raise RuntimeError("feed gone")

    rec = ArchiveRecorder(
        tmp_path,
        DAY,
        master(),
        bad,
        bad,
        stop=dt.time(9, 0, 40),
        now=clock,
        sleep=lambda _s: setattr(clock, "t", clock.t + dt.timedelta(seconds=1)),
    )
    rec.run()
    assert calls[0] >= 2 and clock.t >= ist(9, 0, 40)


# ------------------------------------------------------------------ the shared stream
def shared_stream() -> tuple[Any, list[dict[str, Any]], list[TickData], list[TickData]]:
    from app.adapters.base import InstrumentInfo
    from app.adapters.flattrade.data import FeedMap, FlattradeTickStream, QuoteCache
    from app.adapters.flattrade.symbols import FlattradeSymbols
    from app.adapters.fyers.symbols import SymbolMap

    opt = InstrumentKey.option("NIFTY", dt.date(2026, 12, 15), 25950, OptionType.CE)
    infos = [
        InstrumentInfo(
            key=opt,
            broker_symbol="NSE:NIFTY26D1525950CE",
            lot_size=65,
            tick_size=Decimal("0.05"),
            broker_token="43210",
        )
    ]
    fyers = SymbolMap(
        [
            InstrumentInfo(
                key=opt,
                broker_symbol="NSE:NIFTY26D1525950CE",
                lot_size=65,
                tick_size=Decimal("0.05"),
                broker_token="",
            ),
            InstrumentInfo(
                key=NIFTY,
                broker_symbol="NSE:NIFTY50-INDEX",
                lot_size=1,
                tick_size=Decimal("0.05"),
                broker_token="",
            ),
        ]
    )
    engine_ticks: list[TickData] = []
    tap_ticks: list[TickData] = []
    sent: list[dict[str, Any]] = []
    s = FlattradeTickStream(
        "U",
        "T",
        FeedMap(fyers, FlattradeSymbols(infos)),
        QuoteCache(),
        engine_ticks.append,
        lambda *_a: None,
        app_factory=object,
    )
    s._send = sent.append  # type: ignore[method-assign]
    s._ready = True
    s.tap = tap_ticks.append
    return s, sent, engine_ticks, tap_ticks


def feed_msg(s: Any, exch: str, tok: str, lp: str) -> None:
    import json as _json
    import time as _time

    s._message(
        None, _json.dumps({"t": "tf", "e": exch, "tk": tok, "lp": lp, "ft": str(int(_time.time()))})
    )


def test_archive_only_ticks_never_reach_the_engine() -> None:
    s, sent, engine, tap = shared_stream()
    s.subscribe(["NSE:NIFTY50-INDEX"])  # the engine
    opt = InstrumentKey.option("NIFTY", dt.date(2026, 12, 15), 25950, OptionType.CE)
    s.subscribe_keys([NIFTY, opt])  # the archive
    assert sent == [{"t": "t", "k": "NSE|26000"}, {"t": "t", "k": "NFO|43210"}]
    feed_msg(s, "NSE", "26000", "25930.5")
    feed_msg(s, "NFO", "43210", "120.5")
    assert [t.key for t in engine] == [NIFTY]  # the option went to the archive only
    assert [t.key for t in tap] == [NIFTY, opt]
    s.subscribe(["NSE:NIFTY26D1525950CE"])  # now the engine wants it too (a position)
    feed_msg(s, "NFO", "43210", "121.0")
    assert engine[-1].key == opt
    s.unsubscribe_keys([NIFTY, opt])  # the archive pauses: the engine's scrips stay
    assert all(m["t"] != "u" for m in sent)
    assert s.scrips == ["NSE|26000", "NFO|43210"]


def test_archive_pause_unsubscribes_only_its_own_scrips() -> None:
    s, sent, _engine, _tap = shared_stream()
    s.subscribe(["NSE:NIFTY50-INDEX"])
    opt = InstrumentKey.option("NIFTY", dt.date(2026, 12, 15), 25950, OptionType.CE)
    s.subscribe_keys([NIFTY, opt])
    s.unsubscribe_keys([NIFTY, opt])
    assert sent[-1] == {"t": "u", "k": "NFO|43210"}
    assert s.scrips == ["NSE|26000"]


def test_a_failing_tap_never_disturbs_the_engine() -> None:
    s, _sent, engine, _tap = shared_stream()
    s.subscribe(["NSE:NIFTY50-INDEX"])

    def boom(_t: TickData) -> None:
        raise RuntimeError("disk full")

    s.tap = boom
    feed_msg(s, "NSE", "26000", "25930.5")
    assert [t.key for t in engine] == [NIFTY]


# ------------------------------------------------------------------ raw ticks
def test_raw_ticks_are_exported_for_days_before_today(
    migrated_engine: Engine, tmp_path: Path
) -> None:
    from app.db.models import Tick

    prev = dt.date(2026, 12, 10)
    with Session(migrated_engine) as s:
        for i in range(5):
            at = dt.datetime(2026, 12, 10, 9, 15, i, tzinfo=IST).astimezone(dt.UTC)
            s.add(
                Tick(
                    instrument_key="INDEX|NIFTY",
                    exchange_ts=at,
                    received_ts=at + dt.timedelta(milliseconds=500),
                    ltp=Decimal("25900") + i,
                    bid=None,
                    ask=None,
                    bid_qty=None,
                    ask_qty=None,
                    cum_volume=None,
                    oi=None,
                    source="flattrade",
                )
            )
        at = ist(9, 15)
        s.add(
            Tick(
                instrument_key="INDEX|NIFTY",
                exchange_ts=at,
                received_ts=at,
                ltp=Decimal("1"),
                bid=None,
                ask=None,
                bid_qty=None,
                ask_qty=None,
                cum_volume=None,
                oi=None,
                source="x",
            )
        )
        s.commit()
    done = export_missing_raw(migrated_engine, tmp_path, DAY)
    assert [d["day"] for d in done] == [prev.isoformat()] and done[0]["rows"] == 5
    rows = read_day(tmp_path, prev, "raw")["INDEX|NIFTY"]
    assert [r["ltp"] for r in rows] == [2590000 + 100 * i for i in range(5)]
    assert rows[0]["lag"] == 500 and rows[0]["ms"] == 33300 * 1000 + 500
    assert export_missing_raw(migrated_engine, tmp_path, DAY) == []  # not twice


def test_flattrade_stream_subscribes_by_key() -> None:
    from app.adapters.flattrade.data import FeedMap, FlattradeTickStream, QuoteCache
    from app.adapters.flattrade.symbols import FlattradeSymbols
    from app.adapters.fyers.symbols import SymbolMap

    sent: list[dict[str, Any]] = []
    s = FlattradeTickStream(
        "U",
        "T",
        FeedMap(SymbolMap([]), FlattradeSymbols([])),
        QuoteCache(),
        lambda _t: None,
        lambda *_a: None,
        app_factory=object,
    )
    s._send = sent.append  # type: ignore[method-assign]
    s._ready = True
    s.subscribe_keys([NIFTY, InstrumentKey.index("INDIAVIX"), InstrumentKey.future("NIFTY", DAY)])
    assert sent == [{"t": "t", "k": "NSE|26000#NSE|26017"}]  # the future isn't in this master
    assert s.connected


def test_start_in_engine_wraps_the_engines_stream(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from app.config.loader import load_config
    from app.config.schema import ArchiveConfig
    from app.services.archive import start_in_engine

    made: list[Any] = []

    class S:
        def __init__(self) -> None:
            self.tap: Any = None
            self.keys: list[InstrumentKey] = []

        def subscribe_keys(self, keys: Any) -> None:
            self.keys += list(keys)

        def unsubscribe_keys(self, keys: Any) -> None:
            pass

    def inner(_on_tick: Any, _on_status: Any) -> S:
        made.append(S())
        return made[-1]

    ft = SimpleNamespace(infos=lambda: [SimpleNamespace(key=k) for k in master()])
    feed = SimpleNamespace(
        name="flattrade", stream_factory=inner, client=SimpleNamespace(fmap=SimpleNamespace(ft=ft))
    )
    cfg = load_config().model_copy(update={"archive": ArchiveConfig(dir=str(tmp_path))})
    rec = start_in_engine(cfg, feed, DAY)
    assert rec is not None and feed.stream_factory is not inner
    s1 = feed.stream_factory(None, None)
    assert s1.tap == rec.on_tick
    rec.subscribed = [NIFTY]
    s2 = feed.stream_factory(None, None)  # a new stream object asks again
    assert s2.keys == [NIFTY]
    fy = SimpleNamespace(name="fyers", stream_factory=inner, client=None)
    assert start_in_engine(cfg, fy, DAY) is None  # Fyers days: nothing recorded
    off = cfg.model_copy(update={"archive": ArchiveConfig(enabled=False)})
    assert start_in_engine(off, feed, DAY) is None


def test_archive_service_memory_cap_and_option_fill_key_filter(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """D177: algo-archive has >=450M MemoryMax and fill_from_archive reads only needed keys."""
    from app.config.loader import REPO_ROOT
    from app.research import option_fill as of
    from app.research import tickarchive as ta

    unit = (REPO_ROOT / "deploy" / "linux" / "algo-archive.service").read_text()
    assert "MemoryMax=450M" in unit

    day = dt.date(2026, 12, 16)
    p = ta.day_path(tmp_path, "sec", day)
    rows = {
        "INDEX|NIFTY": [{"t": 34200, "ltp": 2500000}],
        "OPT|NIFTY|2026-12-22|25000|CE": [{"t": 34200, "ltp": 12000}],
        "OPT|NIFTY|2026-12-29|25000|CE": [{"t": 34200, "ltp": 22000}],
        "FUT|NIFTY|2026-12-29": [{"t": 34200, "ltp": 2510000}],
    }
    ta.write_sections(p, rows.items(), "sec")
    seen_keys: list[set[str] | None] = []
    orig = ta.read_day

    def spy_read_day(root: Path, d: dt.date, kind: str = "sec", keys: set[str] | None = None):
        seen_keys.append(keys)
        return orig(root, d, kind, keys)

    monkeypatch.setattr(ta, "read_day", spy_read_day)
    monkeypatch.setattr(of, "_expiry_for", lambda _db, _day, _rule: "2026-12-22")
    monkeypatch.setattr(of, "add_rows", lambda _db, r, _src, _exps: len(r))
    out = of.fill_from_archive(None, tmp_path, ["2026-12-16"], None)  # type: ignore[arg-type]
    assert out == {"2026-12-16": 1}
    assert seen_keys == [{"INDEX|NIFTY", "OPT|NIFTY|2026-12-22|25000|CE"}]
