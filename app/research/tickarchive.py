"""Compact market archive files (D115).

One file per day and kind, gzip text, grouped by instrument:

    data/archive/sec/2026/2026-12-11.csv.gz   one row per instrument per second it changed
    data/archive/raw/2026/2026-12-11.csv.gz   every raw tick the engine stored that day

A line `#<instrument key>` starts a section; the rows after it belong to that instrument
until the next `#` line. Numbers are integers (prices in paise) written as differences
from the previous row of the section (or from this row's price), empty when 0 and `n`
when missing. That keeps a day of ~90 contracts at roughly 5-10 MB with the standard
library only. A section may appear more than once (the recorder restarted): each one
starts again from zero, and readers merge them.

Machine format: use `read_day()` / `iter_file()`; nothing here is meant to be read by eye.
"""

from __future__ import annotations

import datetime as dt
import gzip
import json
import re
import shutil
from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path
from typing import TextIO

# column modes: d = difference from the previous row, r = raw value,
# + / - = this row's price (column "ltp") plus / minus the value
SEC_COLS: tuple[tuple[str, str], ...] = (
    ("t", "d"),  # IST second of the day
    ("ltp", "d"),
    ("hi", "+"),  # highest price seen inside that second
    ("lo", "-"),
    ("bid", "-"),
    ("ask", "+"),
    ("bq", "r"),
    ("aq", "r"),
    ("vol", "d"),  # cumulative day volume
    ("oi", "d"),
)
RAW_COLS: tuple[tuple[str, str], ...] = (
    ("ms", "d"),  # IST millisecond of the day the tick was received
    ("lag", "r"),  # received - exchange time, ms
    ("ltp", "d"),
    ("bid", "-"),
    ("ask", "+"),
    ("bq", "r"),
    ("aq", "r"),
    ("vol", "d"),
    ("oi", "d"),
)
PRICE_COLS = {"ltp", "hi", "lo", "bid", "ask"}
KINDS = {"sec": SEC_COLS, "raw": RAW_COLS}
_DAY = re.compile(r"^(\d{4}-\d{2}-\d{2})\.csv\.gz$")

Row = dict[str, int | None]


def paise(x: object) -> int | None:
    if x is None:
        return None
    try:
        return round(float(str(x)) * 100)
    except ValueError:
        return None


class SectionEncoder:
    """Encodes the rows of ONE instrument; remembers the previous row between calls."""

    def __init__(self, cols: Sequence[tuple[str, str]]) -> None:
        self.cols = tuple(cols)
        self.prev: dict[str, int] = {}

    def line(self, row: Row) -> str:
        ltp = row.get("ltp")
        out: list[str] = []
        for name, mode in self.cols:
            v = row.get(name)
            if v is None:
                out.append("n")
                continue
            if mode == "d":
                d = v - self.prev.get(name, 0)
                self.prev[name] = v
            elif mode == "r":
                out.append(str(v))
                continue
            elif ltp is None:
                out.append("n")
                continue
            else:
                d = v - ltp if mode == "+" else ltp - v
            out.append("" if d == 0 else str(d))
        return ",".join(out).rstrip(",") + "\n"


class SectionDecoder:
    def __init__(self, cols: Sequence[tuple[str, str]]) -> None:
        self.cols = tuple(cols)
        self.prev: dict[str, int] = {}

    def row(self, line: str) -> Row:
        parts = line.rstrip("\n").split(",")
        raw: dict[str, str] = {}
        for i, (name, _mode) in enumerate(self.cols):
            raw[name] = parts[i] if i < len(parts) else ""
        out: Row = {}
        for name, mode in self.cols:  # deltas and raw first: "+"/"-" need this row's ltp
            if mode not in ("d", "r"):
                continue
            s = raw[name]
            if s == "n":
                out[name] = None
            elif mode == "r":
                out[name] = int(s) if s else 0
            else:
                v = self.prev.get(name, 0) + (int(s) if s else 0)
                self.prev[name] = v
                out[name] = v
        ltp = out.get("ltp")
        for name, mode in self.cols:
            if mode in ("d", "r"):
                continue
            s = raw[name]
            if s == "n" or ltp is None:
                out[name] = None
            else:
                d = int(s) if s else 0
                out[name] = ltp + d if mode == "+" else ltp - d
        return out


def day_path(root: Path, kind: str, day: dt.date) -> Path:
    return root / kind / f"{day:%Y}" / f"{day.isoformat()}.csv.gz"


def manifest_path(root: Path, kind: str, day: dt.date) -> Path:
    return day_path(root, kind, day).with_suffix("").with_suffix(".json")


def write_sections(
    path: Path, sections: Iterable[tuple[str, Iterable[Row]]], kind: str = "sec"
) -> dict[str, int]:
    """Write whole sections (already in time order) to a new gzip file; rows per key."""
    cols = KINDS[kind]
    counts: dict[str, int] = {}
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    with gzip.open(tmp, "wt", encoding="ascii", compresslevel=6) as f:
        for key, rows in sections:
            enc = SectionEncoder(cols)
            f.write(f"#{key}\n")
            n = 0
            for r in rows:
                f.write(enc.line(r))
                n += 1
            counts[key] = counts.get(key, 0) + n
    tmp.replace(path)
    return counts


def iter_file(
    path: Path, kind: str = "sec", keys: set[str] | None = None
) -> Iterator[tuple[str, Row]]:
    """(instrument key, decoded row) for every row, streamed (low memory)."""
    cols = KINDS[kind]
    key: str | None = None
    dec = SectionDecoder(cols)
    with gzip.open(path, "rt", encoding="ascii") as f:
        for line in f:
            if line.startswith("#"):
                key = line[1:].strip()
                dec = SectionDecoder(cols)
                continue
            if key is None or (keys is not None and key not in keys) or not line.strip():
                continue  # a skipped section's differences reset at the next "#" line
            yield key, dec.row(line)


def section_keys(path: Path) -> set[str]:
    """Instrument keys present in one archive file."""
    out: set[str] = set()
    with gzip.open(path, "rt", encoding="ascii") as f:
        for line in f:
            if line.startswith("#"):
                out.add(line[1:].strip())
    return out


def read_day(
    root: Path, day: dt.date, kind: str = "sec", keys: set[str] | None = None
) -> dict[str, list[Row]]:
    """All rows of a day by instrument, sorted by time (sections merged)."""
    out: dict[str, list[Row]] = {}
    p = day_path(root, kind, day)
    if not p.exists():
        return out
    for k, r in iter_file(p, kind, keys):
        out.setdefault(k, []).append(r)
    tcol = KINDS[kind][0][0]
    for rows in out.values():
        rows.sort(key=lambda r: r.get(tcol) or 0)
    return out


def append_live(path: Path, key: str, rows: Sequence[Row], enc: SectionEncoder, new: bool) -> None:
    """Append rows to one instrument's live file (each call adds one gzip member, so a
    crash loses at most the rows not yet written)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "at", encoding="ascii", compresslevel=6) as f:
        if new:
            f.write(f"#{key}\n")
        for r in rows:
            f.write(enc.line(r))


def concat_gz(parts: Sequence[Path], dest: Path) -> int:
    """Concatenated gzip members are one valid gzip file: join without recompressing."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    with tmp.open("wb") as out:
        if dest.exists():  # a second finalize of the same day keeps what was there
            with dest.open("rb") as old:
                shutil.copyfileobj(old, out)
        for p in parts:
            with p.open("rb") as f:
                shutil.copyfileobj(f, out)
    tmp.replace(dest)
    return dest.stat().st_size


def stored_days(root: Path) -> list[tuple[dt.date, str, Path]]:
    """Every archived day file, oldest first: (day, kind, path)."""
    out: list[tuple[dt.date, str, Path]] = []
    for kind in KINDS:
        base = root / kind
        if not base.exists():
            continue
        for p in base.glob("*/*.csv.gz"):
            m = _DAY.match(p.name)
            if m:
                out.append((dt.date.fromisoformat(m.group(1)), kind, p))
    out.sort(key=lambda x: (x[0], x[1]))
    return out


def archive_bytes(root: Path) -> int:
    return sum(p.stat().st_size for p in root.rglob("*") if p.is_file()) if root.exists() else 0


def delete_day(root: Path, day: dt.date) -> int:
    """Remove one day (both kinds and their manifests); returns the bytes freed."""
    freed = 0
    for kind in KINDS:
        for p in (day_path(root, kind, day), manifest_path(root, kind, day)):
            if p.exists():
                freed += p.stat().st_size
                p.unlink()
    return freed


def write_manifest(root: Path, kind: str, day: dt.date, info: dict[str, object]) -> None:
    p = manifest_path(root, kind, day)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(info, indent=1, default=str), encoding="utf-8")


def open_text(path: Path) -> TextIO:  # pragma: no cover - convenience for notebooks
    return gzip.open(path, "rt", encoding="ascii")
