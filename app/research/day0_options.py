"""Real next-week option candles on expiry days (Day0, D134).

On an expiry day the engine never trades the expiring contract: it buys NEXT week's. The
5-year history (D117) holds only the nearest contract, so until now those days were
priced by a formula and their chain signals read from the dying contract. Two public
data sets hold next week's contract on many expiry days:

* Dhan's expired-options data as published on Hugging Face (artist-23/nifty-options-data,
  Dec 2020 - Dec 2025, ATM-10..ATM+10, 1-minute OHLC, volume, OI, IV, spot). Its WEEK
  files hold the nearest WEEKLY contract and skip the monthly one; its MONTH files hold
  the nearest monthly. So on a monthly expiry day the WEEK files hold next week's
  contract, and on the expiry day just before a monthly expiry the MONTH files do:
  about 2 expiry days a month.
* An Upstox export (manishbaliii/nifty-options-data, Oct 2024 - Sep 2026 with gaps,
  every strike, expiry named per row): next week's full chain on most of its expiry days.

Both are pinned to a commit and every file's SHA-256 (day0_manifest.json, each hash in
two halves for the repository's secret scanner). Nothing is
stored on trust: for each expiry day the same file's candles of that contract on the
NEXT trading day, when the trusted history holds it as the nearest contract, must match
the trusted history (Dhan: 99% of minutes identical, same vendor; Upstox: 95% within
1%), the expiry day's own candles must NOT be the expiring contract, and the day must
be nearly complete. Accepted days go to data/options_day0.db (same layout as the main
history: days.expiry = the next-week contract), Dhan first, Upstox for the rest. Days
with no accepted data are not traded by the studies.
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.research import dhan_options as dh

DB_PATH = Path("data") / "options_day0.db"
# D152: next week's contract on EVERY trading day (Day1-Day5 of the day-cycle study)
NEXT_PATH = Path("data") / "options_next.db"
CACHE = Path("data") / "day0_cache"
MANIFEST = Path(__file__).with_name("day0_manifest.json")
HF = "https://huggingface.co/datasets"
STEP = 50
STRIKES = 10  # each side of the money, like the main history
IST_S = 19800

SRC_WEEK, SRC_MONTH, SRC_UPSTOX = 0, 1, 2
SRC_NAME = {SRC_WEEK: "dhan-week", SRC_MONTH: "dhan-month", SRC_UPSTOX: "upstox"}

SAME_VENDOR = 0.99  # Dhan files vs the Dhan-based trusted history: identical closes
OTHER_VENDOR = 0.95  # Upstox vs it: close within 1% (or Rs 0.50)
MIN_COMPARED = 1000  # next-day minutes compared (42 series x 375 minutes when complete)
MIN_MINUTES = 300  # minutes of the contract on the expiry day itself
EXPIRING_MAX = 0.5  # share of expiry-day minutes equal to the EXPIRING contract

STAGE = """
CREATE TABLE IF NOT EXISTS stage(
  src INTEGER, day TEXT, strike INTEGER, ot INTEGER, ts INTEGER,
  o INTEGER, h INTEGER, l INTEGER, c INTEGER, v INTEGER, oi INTEGER, iv REAL, spot INTEGER,
  PRIMARY KEY(src, strike, ot, ts)) WITHOUT ROWID;
"""


@dataclass
class Plan:
    """One expiry day: the next-week contract it needs and the day that proves it."""

    day: str  # the expiry day
    expiry: str  # next week's expiry: the contract traded that day
    check_day: str  # next trading day, when the trusted history holds that contract
    kind: str | None  # "WEEK" / "MONTH": which Dhan files hold it that day; None: neither


@dataclass
class Outcome:
    accepted: dict[str, str] = field(default_factory=dict)  # day -> source
    rejected: dict[str, str] = field(default_factory=dict)  # day -> why (last source tried)


def ist_day(ts: int) -> str:
    return dh.ist_day(ts)


def plan(store: sqlite3.Connection, every_day: bool = False) -> list[Plan]:
    """Every expiry day of the trusted history whose next trading day holds next week's
    contract as the nearest (so a source's candles can be checked against it). With
    `every_day` (D152): every trading day, each with the week after its nearest
    contract, checked on the first day that contract is the nearest."""
    days = {d: e for d, e in store.execute("SELECT day, expiry FROM days") if e}
    exps = sorted({r[0] for r in store.execute("SELECT expiry FROM expiries")} | set(days.values()))
    monthly = {max(e for e in exps if e[:7] == m) for m in {e[:7] for e in exps}}
    order = sorted(days)
    nxt_day = {d: order[i + 1] for i, d in enumerate(order[:-1])}
    first_near: dict[str, str] = {}
    for d in order:
        first_near.setdefault(days[d], d)
    idx = {e: i for i, e in enumerate(exps)}
    out: list[Plan] = []
    if every_day:
        for d in order:
            e = days[d]
            i = idx.get(e)
            if i is None or i + 1 >= len(exps):
                continue
            n = exps[i + 1]
            c = first_near.get(n)
            if c is None or c <= d:
                continue
            kind = "WEEK" if e in monthly else "MONTH" if n in monthly else None
            out.append(Plan(d, n, c, kind))
        return out
    for i, d in enumerate(exps):
        if days.get(d) != d or i + 1 >= len(exps) or d not in nxt_day:
            continue
        n, c = exps[i + 1], nxt_day[d]
        if days.get(c) != n:
            continue
        kind = "WEEK" if d in monthly else "MONTH" if n in monthly else None
        out.append(Plan(d, n, c, kind))
    return out


def connect(path: Path | None = None) -> sqlite3.Connection:
    db = dh.connect(path or DB_PATH)
    db.executescript(STAGE)
    return db


# ------------------------------------------------------------------ files
def manifest() -> dict[str, Any]:
    with MANIFEST.open() as f:
        return dict(json.load(f))


def sha256(path: Path) -> str:
    return dh.sha256(path)


def download(
    url: str, dest: Path, tries: int = 8, sleep: Callable[[float], None] = time.sleep
) -> None:
    """Hugging Face limits anonymous downloads (HTTP 429): wait as asked and try again."""
    req = urllib.request.Request(url, headers={"User-Agent": "algo-research/1.0"})  # noqa: S310
    for attempt in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=120) as r, dest.open("wb") as f:  # noqa: S310
                while chunk := r.read(1 << 20):
                    f.write(chunk)
            return
        except urllib.error.HTTPError as e:
            if e.code not in (429, 500, 502, 503, 504) or attempt == tries - 1:
                raise
            wait = e.headers.get("Retry-After") if e.headers else None
            sleep(min(300.0, float(wait) if wait and wait.isdigit() else 15.0 * 2**attempt))
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if attempt == tries - 1:
                raise
            sleep(15.0 * 2**attempt)


def fetch(
    repo: str,
    revision: str,
    path: str,
    sha: str,
    size: int,
    cache: Path,
    get: Callable[[str, Path], None] = download,
) -> Path:
    """The pinned file, downloaded once into the cache and refused unless its size and
    SHA-256 match the manifest."""
    dest = cache / repo.replace("/", "_") / path.replace("/", "_")
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.stat().st_size == size and sha256(dest) == sha:
        return dest
    part = dest.with_suffix(dest.suffix + ".part")
    get(f"{HF}/{repo}/resolve/{revision}/{path}", part)
    got = sha256(part)
    if part.stat().st_size != size or got != sha:
        part.unlink(missing_ok=True)
        raise ValueError(f"{repo}/{path}: SHA-256 {got} is not the pinned {sha}: refused")
    part.replace(dest)
    return dest


def _paise(x: float | None) -> int | None:
    return None if x is None else round(x * 100)


def read_dhan(path: Path, want_days: set[str]) -> list[tuple[Any, ...]]:
    """Rows of a Dhan WEEK/MONTH file on the wanted IST days:
    (day, strike, ot, ts, o, h, l, c, v, oi, iv, spot), prices in paise."""
    import pyarrow as pa
    import pyarrow.compute as pc
    import pyarrow.parquet as pq

    cols = ["timestamp", "open", "high", "low", "close", "volume", "oi", "iv"]
    t = pq.read_table(path, columns=[*cols, "strike_price", "spot", "option_type"])
    wanted = [(dt.date.fromisoformat(d) - dt.date(1970, 1, 1)).days for d in sorted(want_days)]
    day_no = pc.divide(pc.add(t["timestamp"], IST_S), 86400)
    t = t.filter(pc.is_in(day_no, value_set=pa.array(wanted, pa.int64())))
    out = []
    for r in t.to_pylist():
        ts = int(r["timestamp"])
        out.append(
            (
                ist_day(ts),
                round(r["strike_price"]),
                dh.CE if str(r["option_type"]).upper().startswith("C") else dh.PE,
                ts,
                _paise(r["open"]),
                _paise(r["high"]),
                _paise(r["low"]),
                _paise(r["close"]),
                int(r["volume"] or 0),
                int(r["oi"] or 0),
                r["iv"],
                _paise(r["spot"]),
            )
        )
    return out


def read_upstox(path: Path, want: set[tuple[str, str]]) -> Iterable[list[tuple[Any, ...]]]:
    """Per row group, rows whose (IST day, expiry) is wanted, as in `read_dhan` (iv and
    spot None: the spot is taken from the trusted history afterwards)."""
    import pyarrow as pa
    import pyarrow.compute as pc
    import pyarrow.parquet as pq

    keys = pa.array(sorted(f"{d}|{e}" for d, e in want))
    pf = pq.ParquetFile(path)
    cols = ["timestamp", "open", "high", "low", "close", "volume", "oi", "expiry", "strike"]
    for g in range(pf.num_row_groups):
        t = pf.read_row_group(g, columns=[*cols, "option_type"])
        stamp = t["timestamp"]
        key = pc.binary_join_element_wise(pc.utf8_slice_codeunits(stamp, 0, 10), t["expiry"], "|")
        t = t.filter(
            pc.and_(
                pc.is_in(key, value_set=keys),
                pc.equal(pc.utf8_slice_codeunits(t["timestamp"], 19), "+05:30"),
            )
        )
        if t.num_rows == 0:
            continue
        naive = pc.strptime(
            pc.utf8_slice_codeunits(t["timestamp"], 0, 19), "%Y-%m-%dT%H:%M:%S", "s"
        )
        epoch = pc.subtract(pc.cast(naive, pa.int64()), IST_S)
        t = t.append_column("epoch", epoch)
        rows = []
        for r in t.to_pylist():
            ts = int(r["epoch"])
            rows.append(
                (
                    ist_day(ts),
                    round(r["strike"]),
                    dh.CE if str(r["option_type"]).upper().startswith("C") else dh.PE,
                    ts,
                    _paise(r["open"]),
                    _paise(r["high"]),
                    _paise(r["low"]),
                    _paise(r["close"]),
                    int(r["volume"] or 0),
                    int(r["oi"] or 0),
                    None,
                    None,
                )
            )
        yield rows


def stage(db: sqlite3.Connection, src: int, rows: list[tuple[Any, ...]]) -> None:
    db.executemany(
        "INSERT OR REPLACE INTO stage VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [(src, *r) for r in rows],
    )
    db.commit()


# ------------------------------------------------------------------ checks
def _day_bounds(day: str) -> tuple[int, int]:
    d = dt.date.fromisoformat(day)
    return dh.ist_epoch(d, dt.time(0, 0)), dh.ist_epoch(d, dt.time(23, 59))


def trusted_closes(store: sqlite3.Connection, day: str) -> dict[tuple[int, int, int], int]:
    a, b = _day_bounds(day)
    return {
        (k, ot, ts): c
        for k, ot, ts, c in store.execute(
            "SELECT strike, ot, ts, c FROM bars WHERE ts BETWEEN ? AND ?", (a, b)
        )
        if c is not None
    }


def spots(store: sqlite3.Connection, day: str) -> dict[int, int]:
    a, b = _day_bounds(day)
    return {
        ts: s
        for ts, s in store.execute(
            "SELECT ts, max(spot) FROM bars WHERE ts BETWEEN ? AND ? GROUP BY ts", (a, b)
        )
        if s
    }


def _same(a: int, b: int, exact: bool) -> bool:
    return a == b if exact else abs(a - b) <= max(50, 0.01 * b)


def check(
    db: sqlite3.Connection, store: sqlite3.Connection, src: int, p: Plan
) -> tuple[bool, str, int]:
    """Is the staged contract really next week's, and complete? (ok, why, minutes)."""
    exact = src != SRC_UPSTOX
    theirs = {
        (k, ot, ts): c
        for k, ot, ts, c in db.execute(
            "SELECT strike, ot, ts, c FROM stage WHERE src = ? AND day = ?", (src, p.check_day)
        )
    }
    ours = trusted_closes(store, p.check_day)
    both = [k for k in theirs if k in ours and theirs[k] is not None]
    if len(both) < MIN_COMPARED:
        return False, f"check day {p.check_day}: only {len(both)} minutes to compare", 0
    same = sum(_same(theirs[k], ours[k], exact) for k in both) / len(both)
    need = SAME_VENDOR if exact else OTHER_VENDOR
    if same < need:
        return False, f"check day {p.check_day}: {same:.1%} of minutes match (< {need:.0%})", 0
    day_rows = {
        (k, ot, ts): c
        for k, ot, ts, c in db.execute(
            "SELECT strike, ot, ts, c FROM stage WHERE src = ? AND day = ?", (src, p.day)
        )
    }
    minutes = len({k[2] for k in day_rows})
    if minutes < MIN_MINUTES:
        return False, f"only {minutes} minutes on {p.day}", minutes
    expiring = trusted_closes(store, p.day)
    shared = [k for k in day_rows if k in expiring and day_rows[k] is not None]
    if shared:
        eq = sum(day_rows[k] == expiring[k] for k in shared) / len(shared)
        if eq > EXPIRING_MAX:
            return False, f"{eq:.0%} of {p.day} equals the NEAREST contract", minutes
    return True, f"{same:.1%} of {len(both)} check-day minutes match", minutes


def accept(db: sqlite3.Connection, src: int, p: Plan, minutes: int) -> None:
    db.execute(
        "INSERT OR REPLACE INTO bars (strike, ot, ts, o, h, l, c, v, oi, iv, spot, src) "
        "SELECT strike, ot, ts, o, h, l, c, v, oi, iv, spot, ? FROM stage "
        "WHERE src = ? AND day = ?",
        (src, src, p.day),
    )
    db.execute(
        "INSERT OR REPLACE INTO days (day, expiry, expiry_src, minutes, file) VALUES (?,?,?,?,?)",
        (p.day, p.expiry, SRC_NAME[src], minutes, SRC_NAME[src]),
    )
    db.commit()


def fill_upstox_spot(db: sqlite3.Connection, store: sqlite3.Connection, days: set[str]) -> int:
    """Upstox rows carry no index price: take it from the trusted history, and keep only
    strikes within ATM +/- 10 of it (the same band as the main history)."""
    dropped = 0
    for d in sorted(days):
        sp = spots(store, d)
        rows = db.execute(
            "SELECT strike, ot, ts FROM stage WHERE src = ? AND day = ?", (SRC_UPSTOX, d)
        ).fetchall()
        keep, drop = [], []
        for k, ot, ts in rows:
            s = sp.get(ts)
            atm = None if s is None else round(s / 100 / STEP) * STEP
            if atm is None or abs(k - atm) > STRIKES * STEP:
                drop.append((k, ot, ts))
            else:
                keep.append((s, k, ot, ts))
        db.executemany(
            "UPDATE stage SET spot = ? WHERE src = 2 AND strike = ? AND ot = ? AND ts = ?", keep
        )
        db.executemany("DELETE FROM stage WHERE src = 2 AND strike = ? AND ot = ? AND ts = ?", drop)
        dropped += len(drop)
    db.commit()
    return dropped


# ------------------------------------------------------------------ the import
def run(
    store_path: Path,
    day0_path: Path | None = None,
    cache: Path | None = None,
    get: Callable[[str, Path], None] = download,
    keep: bool = False,
    log: Callable[[str], None] = print,
    man: dict[str, Any] | None = None,
    every_day: bool = False,
) -> dict[str, Any]:
    """`every_day` (D152): next week's contract on every trading day, into
    `options_next.db` unless another path is given."""
    man = man or manifest()
    cache = cache or CACHE
    store = sqlite3.connect(f"file:{store_path}?mode=ro", uri=True, timeout=30)
    db = connect(day0_path or (NEXT_PATH if every_day else DB_PATH))
    db.execute("DELETE FROM stage")
    plans = plan(store, every_day)
    done = {r[0] for r in db.execute("SELECT day FROM days")}
    out = Outcome()
    what = "Trading days" if every_day else "Expiry days"
    log(f"{what} in the trusted history: {len(plans)} ({len(done)} already stored)")

    # 1. Dhan WEEK / MONTH files
    by_kind: dict[str, list[Plan]] = {}
    for p in plans:
        if p.kind and p.day not in done:
            by_kind.setdefault(p.kind, []).append(p)
    src_of = {"WEEK": SRC_WEEK, "MONTH": SRC_MONTH}
    dm = man["dhan"]
    for kind, ps in by_kind.items():
        want = {p.day for p in ps} | {p.check_day for p in ps}
        files = [f for f in dm["files"] if f.split("/")[1] == kind]
        log(f"Dhan {kind}: {len(ps)} days, reading {len(files)} files ...")
        for n, f in enumerate(files, 1):
            halves, size = dm["files"][f]
            path = fetch(dm["repo"], dm["revision"], f, "".join(halves), size, cache, get)
            stage(db, src_of[kind], read_dhan(path, want))
            if not keep:
                path.unlink(missing_ok=True)
            if n % 10 == 0:
                log(f"  {n}/{len(files)} files")
        for p in ps:
            ok, why, minutes = check(db, store, src_of[kind], p)
            if ok:
                accept(db, src_of[kind], p, minutes)
                out.accepted[p.day] = SRC_NAME[src_of[kind]]
            else:
                out.rejected[p.day] = f"{SRC_NAME[src_of[kind]]}: {why}"

    # 2. Upstox, for every expiry day still without data
    um = man["upstox"]
    have = done | set(out.accepted)
    rest = [p for p in plans if p.day not in have]
    if rest and um["files"]:
        uwant = {(p.day, p.expiry) for p in rest} | {(p.check_day, p.expiry) for p in rest}
        f = next(iter(um["files"]))
        halves, size = um["files"][f]
        log(f"Upstox: looking for {len(rest)} more days ...")
        path = fetch(um["repo"], um["revision"], f, "".join(halves), size, cache, get)
        for rows in read_upstox(path, uwant):
            stage(db, SRC_UPSTOX, rows)
        if not keep:
            path.unlink(missing_ok=True)
        staged = {r[0] for r in db.execute("SELECT DISTINCT day FROM stage WHERE src = 2")}
        fill_upstox_spot(db, store, staged)
        for p in rest:
            if p.day not in staged:
                continue
            ok, why, minutes = check(db, store, SRC_UPSTOX, p)
            if ok:
                accept(db, SRC_UPSTOX, p, minutes)
                out.accepted[p.day] = SRC_NAME[SRC_UPSTOX]
                out.rejected.pop(p.day, None)
            else:
                out.rejected[p.day] = f"upstox: {why}"
    db.execute("DELETE FROM stage")
    db.commit()
    stored = sorted(r[0] for r in db.execute("SELECT day FROM days"))
    by_src: dict[str, int] = {}
    for (s,) in db.execute("SELECT expiry_src FROM days"):
        by_src[s] = by_src.get(s, 0) + 1
    db.execute("VACUUM")
    db.close()
    store.close()
    return {
        "expiry_days": len(plans),
        "stored": len(stored),
        "stored_by_source": by_src,
        "first": stored[0] if stored else None,
        "last": stored[-1] if stored else None,
        "new": out.accepted,
        "rejected": out.rejected,
        "without_data": len(plans) - len(stored),
    }


def open_day0(path: Path | None = None) -> dh.DhanOptions | None:
    """Read side for the studies (None when nothing was imported)."""
    path = path or DB_PATH
    if not path.exists():
        return None
    with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as c:
        try:
            n = c.execute("SELECT count(*) FROM days").fetchone()[0]
        except sqlite3.Error:
            return None
    return dh.DhanOptions(path) if n else None


def open_next(path: Path | None = None) -> dh.DhanOptions | None:
    """Next week's contract on every stored day (D152), or None."""
    return open_day0(path or NEXT_PATH)


def stored_days(path: Path | None = None) -> dict[str, str]:
    """Expiry day -> next-week expiry held for it."""
    path = path or DB_PATH
    if not path.exists():
        return {}
    with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as c:
        return {d: e for d, e in c.execute("SELECT day, expiry FROM days")}
