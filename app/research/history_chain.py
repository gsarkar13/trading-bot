"""The 5-year option chain for backtests (D145), read from the option history day by day.

The engine's recorded chain exists only from Dec 2026, so before this the Lab could not
test the chain strategies (D130/D144) or the OI filter of live strategy 1 over 5 years.
This serves the same per-minute chains the studies read (`app.research.miner.chain`):

  * the traded contract: the nearest weekly in the option history (`options_dhan.db`),
    and on an expiry day (Day0) next week's from the Day0 store (`options_day0.db`,
    flagged `expiry_day`); an expiry day without it has no chain, so nothing trades on it;
  * a chain stands for the CLOSE of its minute (`at` = minute start + 1 minute), so at a
    view's time t the newest chain is that of the minute that just ended;
  * `at()` / `opening()` match `chain_features.ChainSeries`, so the strategies cannot tell
    the difference; `points(day)` gives `ChainPoint`s for the OI pulse.

The OI pulse reads whole days (one at a time, the last few kept); the chain strategies'
`at()` / `opening()` read single minutes, so memory and time stay small.
"""

from __future__ import annotations

import bisect
import datetime as dt
import sqlite3
from collections import OrderedDict
from collections.abc import Sequence
from pathlib import Path

from app.core.timeutil import IST, to_ist
from app.strategies.chain_features import Chain
from app.strategies.oi import ChainPoint

KEEP_DAYS = 3


def _epoch(d: dt.date, t: dt.time) -> int:
    return int(dt.datetime.combine(d, t, IST).timestamp())


class HistoryChains:
    def __init__(
        self, store: Path, day0: Path | Sequence[Path] | None, expiries: list[dt.date]
    ) -> None:
        """`day0`: the store(s) holding next week's contract on expiry days, in order of
        preference (the first that holds a day wins; Codex on PR #109)."""
        paths = [day0] if isinstance(day0, Path) else list(day0 or [])
        self.day0s = [p for p in paths if p.exists()]
        self.store = store
        self.day0 = self.day0s[0] if self.day0s else None
        self.expiries = sorted(expiries)
        self._db: sqlite3.Connection | None = None
        self._d0s: list[sqlite3.Connection] = []
        self._held: dict[dt.date, tuple[int, dt.date]] | None = None
        self._days: OrderedDict[dt.date, tuple[list[dt.datetime], list[Chain]]] = OrderedDict()
        self._mday: dt.date | None = None  # the day whose single minutes are cached
        self._mins: dict[int, Chain | None] = {}

    # ------------------------------------------------------------------ sources
    def _conn(self) -> sqlite3.Connection:
        if self._db is None:
            self._db = sqlite3.connect(f"file:{self.store}?mode=ro", uri=True, timeout=30)
        return self._db

    def _held_map(self) -> dict[dt.date, tuple[int, dt.date]]:
        if self._held is None:
            self._held = {}
            for i, path in enumerate(self.day0s):
                c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
                self._d0s.append(c)
                for d, e in c.execute("SELECT day, expiry FROM days"):
                    self._held.setdefault(dt.date.fromisoformat(d), (i, dt.date.fromisoformat(e)))
        return self._held

    def day0_held(self) -> dict[dt.date, dt.date]:
        """Expiry day -> next week's expiry, for the days the Day0 store(s) hold."""
        return {d: e for d, (_, e) in self._held_map().items()}

    def contract(self, d: dt.date) -> tuple[sqlite3.Connection, dt.date, bool] | None:
        """(store, expiry, is Day0) of the contract traded on day d; None = no chain."""
        i = bisect.bisect_left(self.expiries, d)
        if i >= len(self.expiries):
            return None
        if self.expiries[i] == d:  # Day0: next week's, from the Day0 store only
            got = self._held_map().get(d)
            if got is None:
                return None
            i, nxt = got
            return self._d0s[i], nxt, True
        return self._conn(), self.expiries[i], False

    # ------------------------------------------------------------------ one day
    def _load(self, d: dt.date) -> tuple[list[dt.datetime], list[Chain]]:
        got = self._days.get(d)
        if got is not None:
            self._days.move_to_end(d)
            return got
        times: list[dt.datetime] = []
        chains: list[Chain] = []
        src = self.contract(d)
        if src is not None:
            db, exp, day0 = src
            a, b = _epoch(d, dt.time(9, 15)), _epoch(d, dt.time(15, 30))
            by: dict[int, Chain] = {}
            for strike, ot, ts, c, oi, spot in db.execute(
                "SELECT strike, ot, ts, c, oi, spot FROM bars WHERE ts >= ? AND ts < ? ORDER BY ts",
                (a, b),
            ):
                if spot is None:
                    continue
                ch = by.get(ts)
                if ch is None:
                    at = dt.datetime.fromtimestamp(ts, dt.UTC) + dt.timedelta(minutes=1)
                    ch = by[ts] = Chain(at, exp, spot / 100, expiry_day=day0)
                side = ch.calls if ot == 0 else ch.puts
                side[int(strike)] = (float(oi or 0), (c or 0) / 100)
            for ts in sorted(by):
                times.append(by[ts].at)
                chains.append(by[ts])
        self._days[d] = (times, chains)
        while len(self._days) > KEEP_DAYS:
            self._days.popitem(last=False)
        return times, chains

    # ------------------------------------------------------------------ one minute
    def _minute(self, d: dt.date, start: dt.datetime) -> Chain | None:
        """The chain of the minute starting at `start` (closing a minute later). A whole
        day already read serves it; otherwise just that minute is read (the chain
        strategies ask for ~40 minutes a day, so a backtest need not read every minute)."""
        got = self._days.get(d)
        if got is not None:
            times, chains = got
            i = bisect.bisect_left(times, start + dt.timedelta(minutes=1))
            if i < len(times) and times[i] == start + dt.timedelta(minutes=1):
                return chains[i]
            return None
        ts = int(start.timestamp())
        if self._mday != d:
            self._mday, self._mins = d, {}
        if ts in self._mins:
            return self._mins[ts]
        ch = None
        src = self.contract(d)
        if src is not None:
            db, exp, day0 = src
            for strike, ot, c, oi, spot in db.execute(
                "SELECT strike, ot, c, oi, spot FROM bars WHERE ts = ?", (ts,)
            ):
                if spot is None:
                    continue
                if ch is None:
                    ch = Chain(start + dt.timedelta(minutes=1), exp, spot / 100, expiry_day=day0)
                side = ch.calls if ot == 0 else ch.puts
                side[int(strike)] = (float(oi or 0), (c or 0) / 100)
        self._mins[ts] = ch
        return ch

    # ------------------------------------------------------------------ ChainSeries API
    def at(self, t: dt.datetime, max_age_s: float = 120.0) -> Chain | None:
        """The newest chain that closed at or before t, if within `max_age_s`."""
        d = to_ist(t).date()
        end = t.replace(second=0, microsecond=0)  # the newest minute close at or before t
        while (t - end).total_seconds() <= max_age_s:
            start = end - dt.timedelta(minutes=1)
            if to_ist(start).date() != d:
                return None
            ch = self._minute(d, start)
            if ch is not None:
                return ch
            end = start
        return None

    def opening(self, day: dt.date, by: dt.time = dt.time(9, 20)) -> Chain | None:
        """The day's first chain closing from 09:16 to `by`."""
        close = dt.datetime.combine(day, dt.time(9, 16), IST)
        last = dt.datetime.combine(day, by, IST)
        while close <= last:
            ch = self._minute(day, close - dt.timedelta(minutes=1))
            if ch is not None:
                return ch
            close += dt.timedelta(minutes=1)
        return None

    def points(self, d: dt.date) -> list[ChainPoint]:
        """The day's chains as recorded-snapshot points, for the OI pulse."""
        out = []
        for c in self._load(d)[1]:
            out.append(
                ChainPoint(
                    c.at,
                    c.spot,
                    {float(k): int(v[0]) for k, v in c.puts.items()},
                    {float(k): int(v[0]) for k, v in c.calls.items()},
                    c.expiry,
                    {float(k): v[1] for k, v in c.puts.items()},
                    {float(k): v[1] for k, v in c.calls.items()},
                    c.expiry_day,
                )
            )
        return out

    def __len__(self) -> int:  # truthy, like a non-empty ChainSeries
        return 1

    def close(self) -> None:
        for c in (self._db, *self._d0s):
            if c is not None:
                c.close()
        self._db, self._d0s, self._held = None, [], None
