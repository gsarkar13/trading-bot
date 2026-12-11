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
    conflict_file,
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
class FakeStream:
    def __init__(self, on_tick: Any, on_status: Any, log: list[str]) -> None:
        self.on_tick, self.on_status, self.log = on_tick, on_status, log
        self.keys: list[InstrumentKey] = []
        self.stopped = False

    def subscribe_keys(self, keys: Any) -> None:
        self.keys += list(keys)
        self.log.append(f"sub {len(keys)}")

    def start(self) -> None:
        self.log.append("start")
        self.on_status("connect", {})

    def stop(self) -> None:
        self.stopped = True
        self.log.append("stop")


class Clock:
    def __init__(self, t: dt.datetime) -> None:
        self.t = t

    def __call__(self) -> dt.datetime:
        return self.t


def recorder(
    tmp_path: Path, clock: Clock, log: list[str], streams: list[FakeStream], **kw: Any
) -> ArchiveRecorder:
    def factory(on_tick: Any, on_status: Any) -> FakeStream:
        s = FakeStream(on_tick, on_status, log)
        streams.append(s)
        return s

    return ArchiveRecorder(
        tmp_path, DAY, master(), factory, underlyings=("NIFTY",), now=clock, **kw
    )


def test_recorder_records_seconds_adds_options_and_pauses(tmp_path: Path) -> None:
    clock, log, streams = Clock(ist(9, 15)), [], []  # type: ignore[var-annotated]
    rec = recorder(tmp_path, clock, log, streams)
    script: list[Any] = []

    def sleep(_s: float) -> None:  # each loop pass moves the clock 1 s and feeds a tick
        n = len(script)
        script.append(n)
        if streams and not streams[-1].stopped and n < 120:
            px = "25931.00" if n % 2 else "25930.00"
            streams[-1].on_tick(tick(NIFTY, clock.t, px))
        if n == 40:
            (tmp_path / PAUSE_FILE).write_text("test", "utf-8")
        if n == 50:
            (tmp_path / PAUSE_FILE).unlink()
        clock.t += dt.timedelta(seconds=1)

    rec.sleep = sleep
    stats = rec.run(ist(9, 17, 30))
    assert log[0].startswith("sub") and "start" in log
    assert log.count("start") == 2 and log.count("stop") == 2  # paused, resumed, stopped
    assert len(rec.subscribed) == 3 + 2 * 21 * 2  # NIFTY, VIX, future + 84 options
    assert stats.pauses and stats.pauses[0] == ["09:15:41", "09:15:51"]
    info = finalize_day(tmp_path, DAY, stats)
    assert info["files"] >= 1 and not (tmp_path / "live" / DAY.isoformat()).exists()
    rows = read_day(tmp_path, DAY)["INDEX|NIFTY"]
    assert len(rows) == 120 - 10  # one row per second with a tick; none while paused
    assert rows[0]["t"] == 33300
    assert info["rows"] == len(rows)
    with gzip.open(day_path(tmp_path, "sec", DAY), "rt") as f:
        assert f.readline() == "#INDEX|NIFTY\n"


def test_recorder_stops_for_the_day_when_the_engine_feed_goes_quiet(tmp_path: Path) -> None:
    clock, log, streams = Clock(ist(10, 0)), [], []  # type: ignore[var-annotated]
    alerts: list[tuple[str, str]] = []
    rec = recorder(
        tmp_path,
        clock,
        log,
        streams,
        engine_feed_ok=lambda: False,
        alert=lambda level, msg: alerts.append((level, msg)),
    )

    def sleep(_s: float) -> None:
        if streams:
            streams[-1].on_tick(tick(NIFTY, clock.t, "25930.00"))
        clock.t += dt.timedelta(seconds=1)

    rec.sleep = sleep
    stats = rec.run(ist(11, 0))
    assert stats.stopped and clock.t < ist(10, 1)  # two failed checks 10 s apart
    assert alerts and alerts[0][0] == "critical"
    assert conflict_file(tmp_path, DAY).exists()
    assert log[-1] == "stop"


def test_engine_quiet_is_ignored_when_our_feed_is_quiet_too(tmp_path: Path) -> None:
    clock, log, streams = Clock(ist(10, 0)), [], []  # type: ignore[var-annotated]
    rec = recorder(tmp_path, clock, log, streams, engine_feed_ok=lambda: False)

    def sleep(_s: float) -> None:
        clock.t += dt.timedelta(seconds=1)

    rec.sleep = sleep
    assert rec.run(ist(10, 2)).stopped == ""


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
