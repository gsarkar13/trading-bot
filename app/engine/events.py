"""Big-event days (D95): no new entries while an event window is on.

`config/calendar/events.yaml` lists the days (Union Budget, RBI policy, election results,
...) with an optional IST time window; without one the whole day is covered. Open
positions are not touched: their stops, targets and the square-off still run.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from app.config.loader import REPO_ROOT
from app.core.timeutil import to_ist

EVENTS = REPO_ROOT / "config" / "calendar" / "events.yaml"


@dataclass(frozen=True)
class Event:
    date: dt.date
    name: str
    start: dt.time | None = None
    end: dt.time | None = None

    def covers(self, now: dt.datetime) -> bool:
        t = to_ist(now)
        if t.date() != self.date:
            return False
        if self.start is None or self.end is None:
            return True
        return self.start <= t.time() < self.end


def _time(v: Any) -> dt.time | None:
    if v is None:
        return None
    if isinstance(v, dt.time):
        return v
    if isinstance(v, int):  # YAML reads 09:30 unquoted as minutes (sexagesimal)
        return dt.time(v // 60, v % 60)
    return dt.time.fromisoformat(str(v))


def load_events(path: Path = EVENTS) -> list[Event]:
    if not path.exists():
        return []
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or []
    out = []
    for r in raw:
        d = r["date"] if isinstance(r["date"], dt.date) else dt.date.fromisoformat(str(r["date"]))
        a, b = _time(r.get("from")), _time(r.get("to"))
        if (a is None) != (b is None):
            raise ValueError(f"event {d} {r.get('name')}: give both from and to, or neither")
        out.append(Event(d, str(r.get("name") or "event"), a, b))
    return out


def event_block(now: dt.datetime, events: list[Event]) -> str | None:
    for e in events:
        if e.covers(now):
            when = "all day" if e.start is None else f"{e.start:%H:%M}-{e.end:%H:%M}"
            return f"event day: {e.name} ({when})"
    return None
