"""NSE calendar files (`config/calendar/nse_<year>.yaml`) and the holiday notices the
watchdog sends on Telegram (D170): the evening before markets close for a holiday (with
the whole closed stretch, e.g. a long weekend) and on the holiday morning; also a note
before a settlement holiday (trading open, only fund settlement shut)."""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

import yaml


def _year(calendar_dir: Path, year: int) -> dict[str, Any]:
    f = calendar_dir / f"nse_{year}.yaml"
    if not f.exists():
        return {}
    return yaml.safe_load(f.read_text(encoding="utf-8")) or {}


def _named(calendar_dir: Path, d: dt.date, section: str) -> str | None:
    for h in _year(calendar_dir, d.year).get(section) or []:
        if str(h.get("date")) == d.isoformat():
            return str(h.get("name") or "holiday")
    return None


def holiday(calendar_dir: Path, d: dt.date) -> str | None:
    """The trading holiday's name on a weekday, else None."""
    return _named(calendar_dir, d, "holidays") if d.weekday() < 5 else None


def closed(calendar_dir: Path, d: dt.date) -> bool:
    return d.weekday() >= 5 or holiday(calendar_dir, d) is not None


def next_open(calendar_dir: Path, d: dt.date) -> dt.date:
    n = d + dt.timedelta(days=1)
    for _ in range(15):
        if not closed(calendar_dir, n):
            break
        n += dt.timedelta(days=1)
    return n


def _fmt(d: dt.date) -> str:
    return f"{d:%a %d %b}"


def eve_notice(calendar_dir: Path, today: dt.date) -> str | None:
    """Sent on the last trading day before a holiday: the closed stretch and why."""
    if closed(calendar_dir, today):
        return None
    reopen = next_open(calendar_dir, today)
    shut = [today + dt.timedelta(days=i) for i in range(1, (reopen - today).days)]
    named = [(d, holiday(calendar_dir, d)) for d in shut]
    hols = [(d, n) for d, n in named if n]
    if hols:
        span = _fmt(shut[0]) if len(shut) == 1 else f"{_fmt(shut[0])} - {_fmt(shut[-1])}"
        why = ", ".join(f"{n} ({_fmt(d)})" for d, n in hols)
        text = (
            f"Market holiday ahead: NSE is closed {span} for {why}. Next trading day "
            f"{_fmt(reopen)}. The engine stays off until then; no /arm needed."
        )
        for d in shut:
            s = _named(calendar_dir, d, "special_sessions")
            if s:
                text += f"\n{_fmt(d)}: {s} (special session); the engine does not trade it."
        return text
    s = _named(calendar_dir, reopen, "settlement_holidays")
    if s and reopen == today + dt.timedelta(days=1):
        return (
            f"Tomorrow {_fmt(reopen)} is a settlement holiday ({s}): trading is open as "
            "usual, only fund settlement moves a day."
        )
    return None


def day_notice(calendar_dir: Path, today: dt.date) -> str | None:
    """Sent on the holiday morning."""
    n = holiday(calendar_dir, today)
    if n is None:
        return None
    return (
        f"Today {_fmt(today)}: NSE holiday ({n}). No trading; the engine stays off. "
        f"Next trading day {_fmt(next_open(calendar_dir, today))}."
    )


def month_entries(calendar_dir: Path, year: int, month: int) -> dict[str, dict[str, str]]:
    """All NSE calendar entries for a YYYY-MM month, keyed by ISO date (D181)."""
    data = _year(calendar_dir, year)
    prefix = f"{year:04d}-{month:02d}-"
    out: dict[str, dict[str, str]] = {}
    for section, kind in (
        ("holidays", "holiday"),
        ("weekend_holidays", "weekend_holiday"),
        ("settlement_holidays", "settlement"),
    ):
        for h in data.get(section) or []:
            ds = str(h.get("date") or "")
            if ds.startswith(prefix) and ds not in out:
                out[ds] = {"kind": kind, "name": str(h.get("name") or "holiday")}
    for s in data.get("special_sessions") or []:
        ds = str(s.get("date") or "")
        if not ds.startswith(prefix):
            continue
        name = str(s.get("name") or "Special session")
        if ds in out:
            out[ds]["special"] = name
        else:
            out[ds] = {"kind": "special", "name": name}
    return dict(sorted(out.items()))
