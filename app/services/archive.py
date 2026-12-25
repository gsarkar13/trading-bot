"""Per-second market archive (D115, D116): recorded inside the engine.

Flattrade allows ONE live data connection per login (a second one drops the first: the
probe of 2026-12-11), so the recorder rides on the engine's connection:

* NIFTY, BANKNIFTY, India VIX, the near-month futures, and NIFTY options of the current
  and next weekly expiry, ATM +/- 10 strikes, CE and PE; the strikes follow the price
* one row per instrument per second in which it changed: last price, the second's
  high/low, bid/ask and their quantities, volume and OI (`app/research/tickarchive.py`)
* written each minute to per-instrument live files by its own thread; after the close
  (`python -m app.services.archive`, algo-archive.timer 15:50) joined into one day file,
  and earlier days' raw ticks copied out of the database (kept after its 30 days)

It never gets in trading's way:
* the ticks of the options it adds never reach the trading loop (filtered on the feed
  thread); a tick costs a dict update under a lock there, nothing more
* `data/archive/PAUSE` (written by the watchdog's server monitor when the box is under
  pressure) stops recording and unsubscribes the archive-only options until removed
* any error in it is logged and swallowed; it never raises into the feed or the engine
* only on Flattrade days (when Fyers serves the data, nothing is recorded)
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import logging
import os
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from app.adapters.base import TickData
from app.core.timeutil import IST, ist_dt, to_ist
from app.core.types import InstrumentKey, OptionType
from app.research.tickarchive import (
    SEC_COLS,
    Row,
    SectionEncoder,
    append_live,
    concat_gz,
    day_path,
    paise,
    write_manifest,
    write_sections,
)

log = logging.getLogger("archive")

PAUSE_FILE = "PAUSE"


def sec_of_day(ts: dt.datetime) -> int:
    t = to_ist(ts)
    return t.hour * 3600 + t.minute * 60 + t.second


def ms_of_day(ts: dt.datetime) -> int:
    t = to_ist(ts)
    return (t.hour * 3600 + t.minute * 60 + t.second) * 1000 + t.microsecond // 1000


# ------------------------------------------------------------------ one second at a time
@dataclass
class _State:
    sec: int = -1
    ltp: int | None = None
    hi: int | None = None
    lo: int | None = None
    bid: int | None = None
    ask: int | None = None
    bq: int | None = None
    aq: int | None = None
    vol: int | None = None
    oi: int | None = None
    dirty: bool = False

    def row(self) -> Row:
        return {
            "t": self.sec,
            "ltp": self.ltp,
            "hi": self.hi,
            "lo": self.lo,
            "bid": self.bid,
            "ask": self.ask,
            "bq": self.bq,
            "aq": self.aq,
            "vol": self.vol,
            "oi": self.oi,
        }


class SecondBook:
    """Collapses the feed into one row per instrument per second. `add` runs on the feed
    thread; `close_before` and `drain` on the main thread."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._st: dict[str, _State] = {}
        self._out: list[tuple[str, Row]] = []
        self.last_seen: dict[str, float] = {}  # when the last tick arrived (epoch s)

    def add(self, t: TickData) -> None:
        ltp = paise(t.ltp)
        if ltp is None:
            return
        key, sec = t.key.canonical, sec_of_day(t.received_ts)
        with self._lock:
            st = self._st.setdefault(key, _State())
            if st.dirty and st.sec != sec:
                self._out.append((key, st.row()))
                st.dirty = False
            if not st.dirty:
                st.sec, st.hi, st.lo = sec, ltp, ltp
            st.ltp = ltp
            st.hi = max(st.hi or ltp, ltp)
            st.lo = min(st.lo or ltp, ltp)
            if t.bid is not None:
                st.bid = paise(t.bid)
            if t.ask is not None:
                st.ask = paise(t.ask)
            if t.bid_qty is not None:
                st.bq = t.bid_qty
            if t.ask_qty is not None:
                st.aq = t.ask_qty
            if t.cum_volume is not None:
                st.vol = t.cum_volume
            if t.oi is not None:
                st.oi = t.oi
            st.dirty = True
            self.last_seen[key] = t.received_ts.timestamp()

    def close_before(self, sec: int) -> None:
        with self._lock:
            for key, st in self._st.items():
                if st.dirty and st.sec < sec:
                    self._out.append((key, st.row()))
                    st.dirty = False

    def drain(self) -> list[tuple[str, Row]]:
        with self._lock:
            out, self._out = self._out, []
        return out

    def price(self, key: str) -> float | None:
        with self._lock:
            st = self._st.get(key)
            return st.ltp / 100 if st and st.ltp else None


# ------------------------------------------------------------------ which contracts
def front_future(
    keys: Iterable[InstrumentKey], u: str, today: dt.date, roll_days: int = 3
) -> InstrumentKey | None:
    """Near-month future, rolled `roll_days` weekdays before expiry (as the recorder)."""
    exps = sorted(
        {
            k.expiry
            for k in keys
            if k.kind == "FUT" and k.underlying == u and k.expiry and k.expiry >= today
        }
    )
    if not exps:
        return None
    first = exps[0]
    days = (first - today).days
    wd = sum(1 for i in range(1, days + 1) if (today + dt.timedelta(days=i)).weekday() < 5)
    if wd < roll_days and len(exps) > 1:
        first = exps[1]
    return InstrumentKey.future(u, first)


def option_window(
    keys: Iterable[InstrumentKey],
    underlying: str,
    today: dt.date,
    spot: float,
    n_expiries: int,
    each_side: int,
) -> list[InstrumentKey]:
    """ATM +/- `each_side` strikes, CE and PE, of the next `n_expiries` expiries."""
    opts = [k for k in keys if k.kind == "OPT" and k.underlying == underlying and k.expiry]
    exps = sorted({k.expiry for k in opts if k.expiry and k.expiry >= today})[:n_expiries]
    have = set(opts)
    out: list[InstrumentKey] = []
    for e in exps:
        strikes = sorted({k.strike for k in opts if k.expiry == e and k.strike is not None})
        if not strikes:
            continue
        atm = min(range(len(strikes)), key=lambda i: (abs(float(strikes[i]) - spot), i))
        for s in strikes[max(0, atm - each_side) : atm + each_side + 1]:
            for ot in (OptionType.CE, OptionType.PE):
                k = InstrumentKey.option(underlying, e, s, ot)
                if k in have:
                    out.append(k)
    return out


# ------------------------------------------------------------------ the recorder
@dataclass
class ArchiveStats:
    rows: dict[str, int] = field(default_factory=dict)
    pauses: list[list[str]] = field(default_factory=list)  # [from, to] IST times


class ArchiveRecorder:
    """Rides on the ENGINE's Flattrade connection (Flattrade allows one per login, D116).

    * `on_tick` is called on the feed thread for every tick; it only updates an in-memory
      second (a dict and a lock), never blocks and never raises into the feed
    * `run()` (its own thread) closes seconds, adds/removes option subscriptions, writes
      the files once a minute and obeys the PAUSE file
    * the options it adds are archive-only: their ticks are not passed to the trading loop
      (the stream filters them), and on PAUSE they are unsubscribed again
    """

    def __init__(
        self,
        root: Path,
        day: dt.date,
        master: Sequence[InstrumentKey],
        subscribe: Callable[[list[InstrumentKey]], None],
        unsubscribe: Callable[[list[InstrumentKey]], None],
        *,
        start: dt.time = dt.time(9, 0),
        stop: dt.time = dt.time(15, 31),
        underlyings: Sequence[str] = ("NIFTY", "BANKNIFTY"),
        option_underlyings: Sequence[str] = ("NIFTY",),
        option_expiries: int = 2,
        each_side: int = 10,
        max_contracts: int = 220,
        now: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC),
        sleep: Callable[[float], None] = time.sleep,
        pid: int | None = None,
    ) -> None:
        self.root, self.day, self.master = root, day, list(master)
        self.live_dir = root / "live" / day.isoformat()
        self.subscribe, self.unsubscribe = subscribe, unsubscribe
        self.start_at, self.stop_at = ist_dt(day, start), ist_dt(day, stop)
        self.now, self.sleep, self.pid = now, sleep, pid
        self.underlyings, self.option_underlyings = tuple(underlyings), tuple(option_underlyings)
        self.option_expiries, self.each_side = option_expiries, each_side
        self.max_contracts = max_contracts
        self.book = SecondBook()
        self.stats = ArchiveStats()
        self.subscribed: list[InstrumentKey] = []
        self.recording = False
        self._enc: dict[str, SectionEncoder] = {}
        self._paused_since: str | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ------------------------------------------------------------ feed thread
    def on_tick(self, t: TickData) -> None:
        if self.recording:
            self.book.add(t)

    # ------------------------------------------------------------ contracts
    def base_keys(self) -> list[InstrumentKey]:
        keys = [InstrumentKey.index(u) for u in self.underlyings]
        keys.append(InstrumentKey.index("INDIAVIX"))
        for u in self.underlyings:
            f = front_future(self.master, u, self.day)
            if f is not None:
                keys.append(f)
        return keys

    def wanted(self) -> list[InstrumentKey]:
        out = list(self.base_keys())
        for u in self.option_underlyings:
            spot = self.book.price(InstrumentKey.index(u).canonical)
            if spot is None:
                continue  # no price yet: options are added once the index ticks
            out += option_window(
                self.master, u, self.day, spot, self.option_expiries, self.each_side
            )
        return out

    def refresh_subscriptions(self) -> int:
        have = set(self.subscribed)
        new = [k for k in self.wanted() if k not in have]
        room = self.max_contracts - len(self.subscribed)
        if room <= 0 or not new:
            return 0
        new = new[:room]
        self.subscribed += new  # kept all day: a strike once watched stays
        self.subscribe(new)
        return len(new)

    # ------------------------------------------------------------ writing
    def flush(self) -> int:
        rows = self.book.drain()
        by_key: dict[str, list[Row]] = {}
        for k, r in rows:
            by_key.setdefault(k, []).append(r)
        for k, rs in by_key.items():
            new = k not in self._enc
            enc = self._enc.setdefault(k, SectionEncoder(SEC_COLS))
            append_live(self.live_dir / (k.replace("|", "_") + ".gz"), k, rs, enc, new)
            self.stats.rows[k] = self.stats.rows.get(k, 0) + len(rs)
        if by_key or self.stats.pauses:
            self.live_dir.mkdir(parents=True, exist_ok=True)
            (self.live_dir / "stats.json").write_text(
                json.dumps({"rows": self.stats.rows, "pauses": self.stats.pauses}), "utf-8"
            )
        return len(rows)

    def paused(self) -> bool:
        return (self.root / PAUSE_FILE).exists()

    def _pause(self, hhmm: str) -> None:
        self.recording = False
        self._paused_since = hhmm
        self.book.close_before(10**6)
        self.unsubscribe(list(self.subscribed))  # the stream keeps what the engine needs
        self.subscribed = []
        log.warning("archive paused (%s)", self.root / PAUSE_FILE)

    # ------------------------------------------------------------ own thread
    def step(self, state: dict[str, float]) -> None:
        now = self.now()
        t = now.timestamp()
        hhmm = to_ist(now).strftime("%H:%M:%S")
        if now < self.start_at:
            return
        if self.paused():
            if self.recording or self._paused_since is None:
                self._pause(hhmm)
            return
        if not self.recording:
            if self._paused_since is not None and state.get("started"):
                self.stats.pauses.append([self._paused_since, hhmm])
            self._paused_since = None
            self.recording = True
            state["started"] = 1
            self.refresh_subscriptions()
        sec = sec_of_day(now)
        if sec != state.get("sec"):
            self.book.close_before(sec)
            state["sec"] = sec
        if t >= state.get("subs", 0):
            self.refresh_subscriptions()
            state["subs"] = t + 15
        if t >= state.get("flush", t + 60):
            self.flush()
            state["flush"] = t + 60
        state.setdefault("flush", t + 60)

    def run(self) -> ArchiveStats:
        state: dict[str, float] = {}
        if self.pid is not None:
            self.root.mkdir(parents=True, exist_ok=True)
            (self.root / "archive.pid").write_text(str(self.pid), "utf-8")
        try:
            while not self._stop.is_set() and self.now() < self.stop_at:
                try:
                    self.step(state)
                except Exception:
                    log.exception("archive step failed")
                self.sleep(0.25)
        finally:
            self.recording = False
            if self._paused_since is not None and state.get("started"):
                self.stats.pauses.append([self._paused_since, "end"])
            self.book.close_before(10**6)
            try:
                self.flush()
            except Exception:
                log.exception("archive: last flush failed")
            if self.subscribed:
                try:
                    self.unsubscribe(list(self.subscribed))
                except Exception:
                    log.exception("archive: unsubscribe failed")
            if self.pid is not None:
                (self.root / "archive.pid").unlink(missing_ok=True)
        return self.stats

    def start(self) -> None:
        self._thread = threading.Thread(target=self.run, name="archive", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 10.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)


# ------------------------------------------------------------------ after the close
def finalize_day(root: Path, day: dt.date, stats: ArchiveStats | None = None) -> dict[str, Any]:
    """Join the live per-instrument files into the day file (no recompression)."""
    live = root / "live" / day.isoformat()
    parts = sorted(live.glob("*.gz")) if live.exists() else []
    if stats is None and (live / "stats.json").exists():
        try:
            j = json.loads((live / "stats.json").read_text("utf-8"))
            stats = ArchiveStats(rows=j.get("rows", {}), pauses=j.get("pauses", []))
        except ValueError:
            stats = None
    info: dict[str, Any] = {"day": day.isoformat(), "kind": "sec", "files": len(parts)}
    if not parts:
        return info
    dest = day_path(root, "sec", day)
    info["bytes"] = concat_gz(parts, dest)
    if stats is not None:
        info.update(
            rows=sum(stats.rows.values()),
            instruments=len(stats.rows),
            rows_by_key=stats.rows,
            pauses=stats.pauses,
        )
    write_manifest(root, "sec", day, info)
    for p in parts:
        p.unlink()
    (live / "stats.json").unlink(missing_ok=True)
    with contextlib.suppress(OSError):
        live.rmdir()
    return info


def export_raw_ticks(db: Engine, root: Path, day: dt.date) -> dict[str, Any]:
    """The engine's raw ticks of `day` (every tick, kept 30 days in the database) ->
    `data/archive/raw/`, so they are kept after the database deletes them."""
    from app.db.models import Tick

    a = ist_dt(day, dt.time(0, 0)).astimezone(dt.UTC)
    b = a + dt.timedelta(days=1)
    with Session(db) as s:
        keys = list(
            s.scalars(
                select(Tick.instrument_key)
                .where(Tick.exchange_ts >= a, Tick.exchange_ts < b)
                .group_by(Tick.instrument_key)
            )
        )

    def rows(key: str) -> Iterable[Row]:
        with Session(db) as s:
            q = (
                select(
                    Tick.received_ts,
                    Tick.exchange_ts,
                    Tick.ltp,
                    Tick.bid,
                    Tick.ask,
                    Tick.bid_qty,
                    Tick.ask_qty,
                    Tick.cum_volume,
                    Tick.oi,
                )
                .where(Tick.instrument_key == key, Tick.exchange_ts >= a, Tick.exchange_ts < b)
                .order_by(Tick.received_ts, Tick.id)
                .execution_options(yield_per=5000)
            )
            for rec_ts, ex_ts, ltp, bid, ask, bq, aq, vol, oi in s.execute(q):
                yield {
                    "ms": ms_of_day(rec_ts),
                    "lag": int((rec_ts - ex_ts).total_seconds() * 1000),
                    "ltp": paise(ltp),
                    "bid": paise(bid),
                    "ask": paise(ask),
                    "bq": bq,
                    "aq": aq,
                    "vol": vol,
                    "oi": oi,
                }

    info: dict[str, Any] = {"day": day.isoformat(), "kind": "raw", "instruments": len(keys)}
    if not keys:
        return info
    path = day_path(root, "raw", day)
    counts = write_sections(path, ((k, rows(k)) for k in sorted(keys)), "raw")
    info.update(rows=sum(counts.values()), rows_by_key=counts, bytes=path.stat().st_size)
    write_manifest(root, "raw", day, info)
    return info


def export_missing_raw(db: Engine, root: Path, before: dt.date) -> list[dict[str, Any]]:
    """Export every day still in the database (before `before`) that has no raw file yet.
    Today's ticks are exported tomorrow, once the engine has stored all of them."""
    out = []
    for d in raw_days_in_db(db):
        if d < before and not day_path(root, "raw", d).exists():
            out.append(export_raw_ticks(db, root, d))
    return out


def raw_days_in_db(db: Engine) -> list[dt.date]:
    from app.db.models import Tick

    with Session(db) as s:
        lo, hi = s.execute(select(func.min(Tick.exchange_ts), func.max(Tick.exchange_ts))).one()
    if lo is None or hi is None:
        return []
    d, end, out = to_ist(lo).date(), to_ist(hi).date(), []
    while d <= end:
        if d.weekday() < 5:
            out.append(d)
        d += dt.timedelta(days=1)
    return out


def start_in_engine(cfg: Any, feed: Any, today: dt.date) -> ArchiveRecorder | None:
    """Build the recorder for the engine's own Flattrade stream (None when switched off
    or when the day's data comes from Fyers)."""
    ac = cfg.archive
    if not ac.enabled:
        return None
    if feed.name != "flattrade":
        log.warning("archive off today: market data comes from %s, not Flattrade", feed.name)
        return None
    master = [i.key for i in feed.client.fmap.ft.infos()]
    holder: dict[str, Any] = {}

    def sub(keys: list[InstrumentKey]) -> None:
        s = holder.get("stream")
        if s is not None:
            s.subscribe_keys(keys)

    def unsub(keys: list[InstrumentKey]) -> None:
        s = holder.get("stream")
        if s is not None:
            s.unsubscribe_keys(keys)

    rec = ArchiveRecorder(
        Path(ac.dir),
        today,
        master,
        sub,
        unsub,
        start=ac.start,
        stop=ac.stop,
        underlyings=ac.underlyings,
        option_underlyings=ac.option_underlyings,
        option_expiries=ac.option_expiries,
        each_side=ac.strikes_each_side,
        max_contracts=ac.max_contracts,
        pid=os.getpid(),
    )
    inner = feed.stream_factory

    def factory(
        on_tick: Callable[[TickData], None], on_status: Callable[[str, dict[str, Any]], None]
    ) -> Any:
        stream = inner(on_tick, on_status)
        stream.tap = rec.on_tick
        holder["stream"] = stream
        if rec.subscribed:  # a new stream object: ask again for what the archive had
            stream.subscribe_keys(list(rec.subscribed))
        return stream

    feed.stream_factory = factory
    return rec


def main() -> int:  # pragma: no cover - runs after the close
    """After the close (algo-archive.timer, 15:50): join today's per-second files into
    the day file and copy earlier days' raw ticks out of the database. The recording
    itself runs inside the engine (D116)."""
    from app.config.loader import load_config
    from app.core.logsetup import setup_logging
    from app.db.session import make_engine

    setup_logging(Path("logs") / f"archive-{dt.datetime.now(IST):%Y%m%d}.log")
    cfg = load_config()
    ac = cfg.archive
    root = Path(ac.dir)
    today = dt.datetime.now(IST).date()
    live = root / "live"
    for d in sorted(live.iterdir()) if live.exists() else []:
        try:
            day = dt.date.fromisoformat(d.name)
        except ValueError:
            continue
        if day == today and dt.datetime.now(IST).time() < ac.stop:
            continue  # still recording
        info = finalize_day(root, day)
        log.info("archive %s: %s rows, %s bytes", day, info.get("rows"), info.get("bytes"))
    db = make_engine(cfg.database.url, cfg.database.sqlite_busy_timeout_ms)
    try:  # D119: today's option minutes into the combined 5-year history (once trusted)
        import gc

        from app.research import dhan_options as dh

        if dh.DB_PATH.exists() and dh.trusted():
            from app.tools.dhan_check import fill_line, run_fill

            odb = dh.connect()
            log.info("option history: %s", fill_line(run_fill(odb, cfg)))
            odb.close()
            gc.collect()
        from app.research import sync as sy

        if dh.DB_PATH.exists() and sy.TOKEN_FILE.exists():  # laptop sync set up (D121)
            sy.snapshot_options(dh.DB_PATH)
    except Exception:
        log.exception("option history fill failed")
    if ac.keep_raw_ticks:
        try:
            for r in export_missing_raw(db, root, today):
                log.info("raw ticks %s: %s rows", r.get("day"), r.get("rows"))
        except Exception:
            log.exception("raw tick export failed")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
