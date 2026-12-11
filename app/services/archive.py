"""Per-second market archive (D115): a small process of its own, beside the engine.

    python -m app.services.archive        (systemd: algo-archive.timer, 09:00 IST)

* its own Flattrade market-data connection (the engine's is never shared or touched)
* NIFTY, BANKNIFTY, India VIX, the near-month futures, and NIFTY options of the current
  and next weekly expiry, ATM +/- 10 strikes, CE and PE; the strikes follow the price
* one row per instrument per second in which it changed: last price, the second's
  high/low, bid/ask and their quantities, volume and OI (`app/research/tickarchive.py`)
* written each minute to per-instrument live files; after the close joined into one
  day file, and the engine's raw ticks of the day exported beside it (kept forever,
  while the database deletes them after 30 days)

It never gets in trading's way:
* systemd caps it (CPU quota, memory limit, lowest CPU and disk priority)
* `data/archive/PAUSE` (written by the watchdog's server monitor when the box is under
  pressure) disconnects it until the file is removed
* if the engine's market data goes quiet while the archive's own feed is fine, it
  assumes a clash, stops for the day and says so on Telegram
* it refuses to start until `algo-tool archive probe` has shown that a second
  Flattrade connection does not disconnect the first one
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
from typing import Any, Protocol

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
PROBE_FILE = "probe_ok.json"


def conflict_file(root: Path, day: dt.date) -> Path:
    return root / f"conflict_{day.isoformat()}.json"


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


class Stream(Protocol):
    def subscribe_keys(self, keys: Sequence[InstrumentKey]) -> None: ...
    def start(self) -> None: ...
    def stop(self) -> None: ...


# ------------------------------------------------------------------ the recorder
@dataclass
class ArchiveStats:
    rows: dict[str, int] = field(default_factory=dict)
    disconnects: list[list[str]] = field(default_factory=list)  # [from, to] IST times
    pauses: list[list[str]] = field(default_factory=list)
    stopped: str = ""


class ArchiveRecorder:
    def __init__(
        self,
        root: Path,
        day: dt.date,
        master: Sequence[InstrumentKey],
        stream_factory: Callable[
            [Callable[[TickData], None], Callable[[str, dict[str, Any]], None]], Stream
        ],
        *,
        underlyings: Sequence[str] = ("NIFTY", "BANKNIFTY"),
        option_underlyings: Sequence[str] = ("NIFTY",),
        option_expiries: int = 2,
        each_side: int = 10,
        max_contracts: int = 220,
        now: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC),
        engine_feed_ok: Callable[[], bool | None] = lambda: None,
        alert: Callable[[str, str], None] = lambda level, msg: None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.root, self.day, self.master = root, day, list(master)
        self.live_dir = root / "live" / day.isoformat()
        self.factory, self.now, self.sleep = stream_factory, now, sleep
        self.underlyings, self.option_underlyings = tuple(underlyings), tuple(option_underlyings)
        self.option_expiries, self.each_side, self.max_contracts = (
            option_expiries,
            each_side,
            max_contracts,
        )
        self.engine_feed_ok, self.alert = engine_feed_ok, alert
        self.book = SecondBook()
        self.stats = ArchiveStats()
        self.subscribed: list[InstrumentKey] = []
        self.stream: Stream | None = None
        self._enc: dict[str, SectionEncoder] = {}
        self._down_since: str | None = None
        self._paused_since: str | None = None
        self._bad_guard = 0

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
        self.subscribed += new  # never unsubscribed during the day: a strike once watched stays
        if self.stream is not None:
            self.stream.subscribe_keys(new)
        return len(new)

    # ------------------------------------------------------------ feed
    def _status(self, kind: str, msg: dict[str, Any]) -> None:
        hhmm = to_ist(self.now()).strftime("%H:%M:%S")
        if kind == "close" and self._down_since is None:
            self._down_since = hhmm
        elif kind == "connect" and self._down_since is not None:
            self.stats.disconnects.append([self._down_since, hhmm])
            self._down_since = None
        elif kind == "error":
            log.warning("archive feed: %s", str(msg)[:200])

    def connect(self) -> None:
        if self.stream is not None:
            return
        self.stream = self.factory(self.book.add, self._status)
        if self.subscribed:
            self.stream.subscribe_keys(list(self.subscribed))
        self.stream.start()

    def disconnect(self) -> None:
        if self.stream is not None:
            try:
                self.stream.stop()
            except Exception:
                log.exception("could not stop the archive feed")
            self.stream = None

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
        return len(rows)

    # ------------------------------------------------------------ guards
    def paused(self) -> bool:
        return (self.root / PAUSE_FILE).exists()

    def check_guard(self) -> bool:
        """False = stop for the day: the engine's data went quiet while ours is live."""
        own = self.book.last_seen.get(InstrumentKey.index("NIFTY").canonical)
        if own is None or self.now().timestamp() - own > 15:
            self._bad_guard = 0
            return True  # our feed is quiet too: the market or the network, not a clash
        ok = self.engine_feed_ok()
        self._bad_guard = self._bad_guard + 1 if ok is False else 0
        return self._bad_guard < 2

    # ------------------------------------------------------------ main loop
    def run(self, stop_at: dt.datetime) -> ArchiveStats:
        last_sec = -1
        next_flush = next_subs = next_guard = 0.0
        self.refresh_subscriptions()
        try:
            while self.now() < stop_at:
                mono = self.now().timestamp()
                hhmm = to_ist(self.now()).strftime("%H:%M:%S")
                if self.paused():
                    if self.stream is not None:
                        self.disconnect()
                        self._paused_since = hhmm
                        log.warning("archive paused (%s)", self.root / PAUSE_FILE)
                elif self.stream is None:
                    if self._paused_since is not None:
                        self.stats.pauses.append([self._paused_since, hhmm])
                        self._paused_since = None
                    self.connect()
                sec = sec_of_day(self.now())
                if sec != last_sec:
                    self.book.close_before(sec)
                    last_sec = sec
                if mono >= next_subs:
                    self.refresh_subscriptions()
                    next_subs = mono + 15
                if mono >= next_flush:
                    self.flush()
                    next_flush = mono + 60
                if mono >= next_guard and self.stream is not None:
                    next_guard = mono + 10
                    if not self.check_guard():
                        self.stats.stopped = f"{hhmm}: engine market data went quiet"
                        self.alert(
                            "critical",
                            "Archive stopped for today: the engine's market data went quiet "
                            "while the archive's own connection was live. Trading data comes "
                            "first, so the archive will not reconnect today.",
                        )
                        conflict_file(self.root, self.day).write_text(
                            json.dumps({"at": hhmm, "why": "engine feed quiet"}), "utf-8"
                        )
                        break
                self.sleep(0.2)
        finally:
            self.disconnect()
            self.book.close_before(10**6)
            self.flush()
            if self._paused_since is not None:
                self.stats.pauses.append([self._paused_since, "end"])
        return self.stats


# ------------------------------------------------------------------ after the close
def finalize_day(root: Path, day: dt.date, stats: ArchiveStats | None = None) -> dict[str, Any]:
    """Join the live per-instrument files into the day file (no recompression)."""
    live = root / "live" / day.isoformat()
    parts = sorted(live.glob("*.gz")) if live.exists() else []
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
            disconnects=stats.disconnects,
            pauses=stats.pauses,
            stopped=stats.stopped,
        )
    write_manifest(root, "sec", day, info)
    for p in parts:
        p.unlink()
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
                select(Tick)
                .where(Tick.instrument_key == key, Tick.exchange_ts >= a, Tick.exchange_ts < b)
                .order_by(Tick.received_ts, Tick.id)
                .execution_options(yield_per=5000)
            )
            for t in s.scalars(q):
                yield {
                    "ms": ms_of_day(t.received_ts),
                    "lag": int((t.received_ts - t.exchange_ts).total_seconds() * 1000),
                    "ltp": paise(t.ltp),
                    "bid": paise(t.bid),
                    "ask": paise(t.ask),
                    "bq": t.bid_qty,
                    "aq": t.ask_qty,
                    "vol": t.cum_volume,
                    "oi": t.oi,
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


def engine_feed_fn(
    db: Engine, pid_files: Sequence[Path], now: Callable[[], dt.datetime]
) -> Callable[[], bool | None]:
    """None when the engine isn't running or the market is shut; else whether its last
    NIFTY tick is under 45 s old."""
    from app.db.models import Tick

    def alive() -> bool:
        for f in pid_files:
            try:
                pid = int(f.read_text(encoding="utf-8").strip().splitlines()[0])
            except (OSError, ValueError, IndexError):
                continue
            return Path(f"/proc/{pid}").exists() if os.name == "posix" else True
        return False

    def ok() -> bool | None:
        t = to_ist(now()).time()
        if not (dt.time(9, 16) <= t <= dt.time(15, 29)) or not alive():
            return None
        with Session(db) as s:
            last = s.scalar(
                select(func.max(Tick.exchange_ts)).where(Tick.instrument_key == "INDEX|NIFTY")
            )
        if last is None:
            return None
        if last.tzinfo is None:
            last = last.replace(tzinfo=dt.UTC)
        return (now() - last).total_seconds() < 45

    return ok


def main() -> int:  # pragma: no cover - needs a live broker login
    from app.adapters.flattrade.auth import VAULT_KEY, FlattradeToken
    from app.adapters.flattrade.data import FeedMap, FlattradeTickStream, QuoteCache
    from app.adapters.flattrade.symbols import MASTER_URLS, FlattradeSymbols, parse_nfo_master
    from app.adapters.fyers.session import open_vault
    from app.adapters.fyers.symbols import SymbolMap
    from app.config.loader import REPO_ROOT, load_config
    from app.config.secrets import Secrets
    from app.core.logsetup import setup_logging
    from app.db.session import make_engine
    from app.engine.alerts import AlertBus
    from app.services.execution_setup import _download
    from app.services.recorder import is_trading_day

    setup_logging(Path("logs") / f"archive-{dt.datetime.now(IST):%Y%m%d}.log")
    cfg = load_config()
    ac = cfg.archive
    root = Path(ac.dir)
    today = dt.datetime.now(IST).date()
    if not ac.enabled:
        log.info("archive switched off (archive.enabled)")
        return 0
    ok, why = is_trading_day(today, REPO_ROOT / "config" / "calendar")
    if not ok:
        log.info("not a trading day: %s", why)
        return 0
    if not (root / PROBE_FILE).exists():
        log.error("not started: run `sudo algo-tool archive probe` once first")
        return 3
    if conflict_file(root, today).exists():
        log.error("stopped earlier today after a clash with the engine's feed")
        return 0
    db = make_engine(cfg.database.url, cfg.database.sqlite_busy_timeout_ms)
    bus = AlertBus(db, "archive", lambda: dt.datetime.now(dt.UTC))
    raw = open_vault(Secrets()).get(VAULT_KEY)
    if not raw:
        log.error("no Flattrade login today")
        return 2
    tok = FlattradeToken.from_json(raw).require_valid(dt.datetime.now(dt.UTC))
    ft = FlattradeSymbols(parse_nfo_master(_download(MASTER_URLS["NFO_INDEX"])))
    fmap = FeedMap(SymbolMap([]), ft)
    cache = QuoteCache()
    master = [i.key for i in ft.infos()]
    (root / "archive.pid").parent.mkdir(parents=True, exist_ok=True)
    (root / "archive.pid").write_text(str(os.getpid()), "utf-8")

    def factory(
        on_tick: Callable[[TickData], None], on_status: Callable[[str, dict[str, Any]], None]
    ) -> Stream:
        return FlattradeTickStream(tok.client_id, tok.token, fmap, cache, on_tick, on_status)

    iid = cfg.instance.instance_id
    rec = ArchiveRecorder(
        root,
        today,
        master,
        factory,
        underlyings=ac.underlyings,
        option_underlyings=ac.option_underlyings,
        option_expiries=ac.option_expiries,
        each_side=ac.strikes_each_side,
        max_contracts=ac.max_contracts,
        engine_feed_ok=engine_feed_fn(
            db,
            [Path("data") / f"engine-{iid}.pid", Path("data") / f"engine-{iid}.lock"],
            lambda: dt.datetime.now(dt.UTC),
        ),
        alert=lambda level, msg: bus.emit(level, "SERVER", msg),  # type: ignore[arg-type]
    )
    stats = rec.run(ist_dt(today, ac.stop))
    info = finalize_day(root, today, stats)
    log.info("archive %s: %s rows, %s bytes", today, info.get("rows"), info.get("bytes"))
    if ac.keep_raw_ticks:
        try:
            for r in export_missing_raw(db, root, today):
                log.info("raw ticks %s: %s rows", r.get("day"), r.get("rows"))
        except Exception:
            log.exception("raw tick export failed")
    (root / "archive.pid").unlink(missing_ok=True)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
