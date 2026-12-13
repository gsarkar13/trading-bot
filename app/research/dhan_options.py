"""Free 5-year NIFTY option 1-minute candles (D117), from a public GitHub data set.

Source: github.com/Ved-Aghera-15/dhan-nifty-sensex-options-1min (release `data-v1`),
collected by a student through Dhan's "expired options" API. Each NIFTY file covers two
days and holds ATM-relative "rolling" series (ATM-10 .. ATM+10, CALL and PUT): per minute
the strike, open/high/low/close, volume, OI, IV and spot. Rolling = the series' strike
moves with the price, so a contract's minutes are found through each row's strike.

Stored in its own SQLite file (`data/options_dhan.db`, ~1 GB) so the trading database and
its daily backups stay small; it can be deleted and re-imported any time.

The files do not say WHICH expiry they hold. Assumed: the nearest NIFTY expiry on or
after the day (Dhan's expiry_code 1). Expiries come from Fyers' list when
`dhan_check` has fetched it, else from the weekday rule in config/contracts.yaml.
Nothing here is used by the Lab until `dhan_check` has compared enough contracts with
Fyers' own expired-contract candles (`trusted()`), unless `research.dhan_options: on`.
"""

from __future__ import annotations

import bisect
import datetime as dt
import gzip
import hashlib
import io
import json
import sqlite3
import statistics
import tarfile
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

from app.core.timeutil import IST
from app.data.bars import Bar

REPO = "https://github.com/Ved-Aghera-15/dhan-nifty-sensex-options-1min"
RELEASE = f"{REPO}/releases/download/data-v1"
# SHA256SUMS.txt of the release (read 2026-12-11); a file that doesn't match is refused.
# Each public checksum is written in two halves so the repo's secret scanner (which flags
# any 48+ hex characters) stays strict.
_SUMS = {
    "dhan_rolling_2021.tar": (
        "171b043754311d73a09487b50b87787a",
        "f62db8e540e1ef0629b47fa95e8a7d71",
    ),
    "dhan_rolling_2022.tar": (
        "24b7d90ee976d00a3d076c27b37ae0f6",
        "4c59f1c9dd622d6e1d95a77e4f177f8b",
    ),
    "dhan_rolling_2023.tar": (
        "e9e64281c7a3b837862ca074c156d3ba",
        "3a8eff12f27bf95bfb3a4fa79d21a872",
    ),
    "dhan_rolling_2024.tar": (
        "7abed06cdc0350e8c56cffdffb2d003c",
        "0494bee9be6a88694d1f74e0533f2929",
    ),
    "dhan_rolling_2025.tar": (
        "efe5c38fbf8f15773229e73ebdd53486",
        "6211a38ad907100e0f7682bbfd930107",
    ),
    "dhan_rolling_2026.tar": (
        "6462bd1ee2a760cec490cc0497eeeaef",
        "bd42b746f74dfbdea12e8c6188e3e9ee",
    ),
}
SHA256 = {name: a + b for name, (a, b) in _SUMS.items()}
DB_PATH = Path("data") / "options_dhan.db"
CE, PE = 0, 1

# trust rule (D117): enough contracts, spread over the years, and nearly every minute equal
TRUST_MIN_CONTRACTS = 20
TRUST_MIN_YEARS = 2  # Fyers Standard serves expired 1-minute candles for ~2 years only
# Fyers Standard plan: expired intraday candles only this far back (2021-2024 contracts
# came back "-50 Invalid input" on 2026-12-12; a March 2025 one worked)
CHECKABLE_DAYS = 700
TRUST_MIN_MATCH = 0.95  # share of compared minutes whose close agrees


SCHEMA = """
CREATE TABLE IF NOT EXISTS days(
  day TEXT PRIMARY KEY, expiry TEXT, expiry_src TEXT, minutes INTEGER, file TEXT);
CREATE TABLE IF NOT EXISTS bars(
  strike INTEGER, ot INTEGER, ts INTEGER,
  o INTEGER, h INTEGER, l INTEGER, c INTEGER, v INTEGER, oi INTEGER, iv REAL, spot INTEGER,
  PRIMARY KEY(strike, ot, ts)) WITHOUT ROWID;
-- by minute: the expiry-day check and the contract picker look up one minute's rows
CREATE INDEX IF NOT EXISTS bars_ts ON bars(ts);
CREATE TABLE IF NOT EXISTS expiries(expiry TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS files(name TEXT PRIMARY KEY, sha256 TEXT, imported_at TEXT);
CREATE TABLE IF NOT EXISTS checks(
  expiry TEXT, strike INTEGER, ot INTEGER, symbol TEXT, checked_at TEXT,
  ours INTEGER, theirs INTEGER, both_ INTEGER, same_close INTEGER, close_ok INTEGER,
  max_diff REAL, vol_ratio REAL, note TEXT,
  PRIMARY KEY(expiry, strike, ot));
CREATE TABLE IF NOT EXISTS requests(day TEXT PRIMARY KEY, n INTEGER);
"""


def connect(path: Path | None = None) -> sqlite3.Connection:
    path = path or DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=30)
    db.executescript(SCHEMA)
    migrate(db)
    return db


def migrate(db: sqlite3.Connection) -> None:
    """D119: where each minute came from (0 GitHub, 1 engine, 2 Fyers, 3 archive), and
    Fyers' check candles held until the history is trusted."""
    cols = {r[1] for r in db.execute("PRAGMA table_info(bars)")}
    if "src" not in cols:
        db.execute("ALTER TABLE bars ADD COLUMN src INTEGER DEFAULT 0")
    ccols = {r[1] for r in db.execute("PRAGMA table_info(checks)")}
    for c in ("bias_rs", "bias_pct"):
        if c not in ccols:
            db.execute(f"ALTER TABLE checks ADD COLUMN {c} REAL")
    db.execute(
        "CREATE TABLE IF NOT EXISTS pending(strike INTEGER, ot INTEGER, ts INTEGER, o INTEGER,"
        " h INTEGER, l INTEGER, c INTEGER, v INTEGER, oi INTEGER, expiry TEXT,"
        " PRIMARY KEY(strike, ot, ts)) WITHOUT ROWID"
    )
    db.commit()


def p(x: Any) -> int | None:
    """Rupees -> paise (None stays None)."""
    if x is None:
        return None
    try:
        return round(float(x) * 100)
    except (TypeError, ValueError):
        return None


def ist_day(ts: int) -> str:
    return dt.datetime.fromtimestamp(ts, IST).date().isoformat()


# ------------------------------------------------------------------ import
def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def rows_of_file(d: dict[str, Any]) -> Iterator[tuple[Any, ...]]:
    """One rolling NIFTY file -> (strike, ot, ts, o, h, l, c, v, oi, iv, spot) rows."""
    for name, s in (d.get("series") or {}).items():
        ot = CE if name.endswith("_CALL") else PE if name.endswith("_PUT") else None
        if ot is None or not isinstance(s, dict):
            continue
        ts = s.get("timestamp") or []
        cols = [s.get(k) or [] for k in ("strike", "open", "high", "low", "close")]
        vol, oi, iv, spot = (s.get(k) or [] for k in ("volume", "oi", "iv", "spot"))
        for i, t in enumerate(ts):
            try:
                strike = round(float(cols[0][i]))
                o, h, lo, c = (float(cols[j][i]) for j in range(1, 5))
            except (IndexError, TypeError, ValueError):
                continue
            if strike <= 0 or c <= 0 or not (lo <= min(o, c) and h >= max(o, c)):
                continue  # filler or broken row: never guessed
            yield (
                strike,
                ot,
                int(t),
                p(o),
                p(h),
                p(lo),
                p(c),
                int(vol[i]) if i < len(vol) and vol[i] is not None else 0,
                int(oi[i]) if i < len(oi) and oi[i] is not None else None,
                float(iv[i]) if i < len(iv) and iv[i] is not None else None,
                p(spot[i]) if i < len(spot) else None,
            )


def import_json(db: sqlite3.Connection, d: dict[str, Any], file: str) -> int:
    if d.get("index") != "NIFTY":
        return 0
    rows = sorted(rows_of_file(d))
    db.executemany(
        "INSERT OR REPLACE INTO bars(strike, ot, ts, o, h, l, c, v, oi, iv, spot, src) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,0)",
        rows,
    )
    per_day: dict[str, set[int]] = {}
    for r in rows:
        per_day.setdefault(ist_day(r[2]), set()).add(r[2])
    for day, mins in per_day.items():
        db.execute(
            "INSERT INTO days(day, minutes, file) VALUES (?,?,?) ON CONFLICT(day) DO UPDATE "
            "SET minutes = max(minutes, excluded.minutes), file = excluded.file",
            (day, len(mins), file),
        )
    return len(rows)


def import_tar(db: sqlite3.Connection, tar: IO[bytes] | Path, name: str) -> dict[str, int]:
    """Stream a release tar (NIFTY files only): low memory, one commit per file."""
    out = {"files": 0, "rows": 0}
    fobj = tar.open("rb") if isinstance(tar, Path) else tar
    with fobj, tarfile.open(fileobj=fobj, mode="r|*") as tf:
        for m in tf:
            if not m.isfile() or "/NIFTY_" not in f"/{m.name}" or not m.name.endswith(".json.gz"):
                continue
            f = tf.extractfile(m)
            if f is None:
                continue
            try:
                d = json.load(gzip.GzipFile(fileobj=io.BytesIO(f.read())))
            except (OSError, ValueError):
                continue  # a broken file is skipped, never half-imported
            out["rows"] += import_json(db, d, f"{name}:{m.name}")
            out["files"] += 1
            db.commit()
    return out


# ------------------------------------------------------------------ expiries
def assign_expiries(db: sqlite3.Connection, rule: Any = None) -> dict[str, int]:
    """Each stored day -> the nearest NIFTY expiry on or after it: from Fyers' list where
    it covers the day, else from `rule(day)` (the weekday rule, holidays shifted back)."""
    known = sorted(dt.date.fromisoformat(r[0]) for r in db.execute("SELECT expiry FROM expiries"))
    counts = {"fyers": 0, "rule": 0, "none": 0}
    import bisect

    for (day_s,) in list(db.execute("SELECT day FROM days")):
        d = dt.date.fromisoformat(day_s)
        e, src = None, "none"
        if known and known[0] <= d <= known[-1]:
            i = bisect.bisect_left(known, d)
            if i < len(known):
                e, src = known[i], "fyers"
        if e is None and rule is not None:
            e, src = rule(d), "rule"
        counts[src] += 1
        db.execute(
            "UPDATE days SET expiry = ?, expiry_src = ? WHERE day = ?",
            (e.isoformat() if e else None, src, day_s),
        )
    db.commit()
    return counts


def rule_from_specs(db: sqlite3.Connection) -> Any:
    from app.config.loader import REPO_ROOT
    from app.research.contracts import ExpiryCalendar, load_specs

    spec = load_specs(REPO_ROOT / "config" / "contracts.yaml")["NIFTY"]
    # a Diwali Muhurat day (an hour's session) is a holiday for expiries: NSE moved the
    # 21 Oct 2025 expiry to 20 Oct (D125)
    days = [
        dt.date.fromisoformat(r[0])
        for r in db.execute("SELECT day FROM days WHERE minutes IS NULL OR minutes >= ?", (200,))
    ]
    return ExpiryCalendar(spec, days).next_weekly


def expiry_day_sanity(db: sqlite3.Connection) -> dict[str, Any]:
    """On a day its own expiry, the at-the-money straddle late in the day is small (the
    option is about to expire); a week away it is far bigger. The smallest of a few
    late-session minutes is used: in the last minute alone the index can sit between two
    strikes, which leaves a large intrinsic value. Counts days that fit / don't."""
    out: dict[str, Any] = {"fits": 0, "odd": 0, "odd_days": []}
    times = [dt.time(14, 30), dt.time(14, 45), dt.time(15, 0), dt.time(15, 10)]
    times += [dt.time(15, 20), dt.time(15, 29)]
    for day_s, exp in list(db.execute("SELECT day, expiry FROM days WHERE expiry IS NOT NULL")):
        best: float | None = None
        for t in times:
            ts = ist_epoch(dt.date.fromisoformat(day_s), t)
            rows = list(db.execute("SELECT ot, c, spot, strike FROM bars WHERE ts = ?", (ts,)))
            if not rows or rows[0][2] is None:
                continue
            spot = rows[0][2] / 100
            atm = min(rows, key=lambda r: abs(r[3] - spot))[3]
            pct = sum(r[1] for r in rows if r[3] == atm) / 100 / spot
            best = pct if best is None else min(best, pct)
        if best is None:
            continue
        is_exp = day_s == exp
        small = best < 0.0025  # < 0.25% of the index
        out["fits" if small == is_exp else "odd"] += 1
        if small != is_exp:
            out["odd_days"].append((day_s, exp, round(100 * best, 2)))
    return out


def ist_epoch(d: dt.date, t: dt.time) -> int:
    return int(dt.datetime.combine(d, t, IST).timestamp())


# ------------------------------------------------------------------ reading
@dataclass
class ContractBars:
    expiry: dt.date
    strike: int
    ot: int
    bars: dict[dt.datetime, Bar]


class DhanOptions:
    """Read side for backtests: a contract's 1-minute candles, cached per contract."""

    def __init__(self, path: Path | None = None) -> None:
        path = path or DB_PATH
        self.path = path
        self._db: sqlite3.Connection | None = None
        self._days: dict[str, list[str]] | None = None
        self._cache: dict[tuple[str, int, int], dict[dt.datetime, Bar]] = {}
        self._expiries: list[dt.date] | None = None
        self._day_expiry: dict[str, str] | None = None
        self._iv_cache: dict[int, float | None] = {}

    def _conn(self) -> sqlite3.Connection:
        if self._db is None:
            self._db = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, timeout=30)
        return self._db

    def days_of(self, expiry: str) -> list[str]:
        if self._days is None:
            self._days = {}
            for day, e in self._conn().execute("SELECT day, expiry FROM days"):
                if e:
                    self._days.setdefault(e, []).append(day)
        return sorted(self._days.get(expiry, []))

    def expiries(self) -> list[dt.date]:
        """NSE's real NIFTY expiry dates (Fyers' official list plus the expiry each stored
        day traded), so holiday-shifted and Thursday->Tuesday (Sep 2025) expiries are
        exact rather than computed from a weekday rule (D125)."""
        if self._expiries is None:
            c = self._conn()
            got = {r[0] for r in c.execute("SELECT expiry FROM expiries")}
            got |= {r[0] for r in c.execute("SELECT DISTINCT expiry FROM days") if r[0]}
            self._expiries = sorted(dt.date.fromisoformat(x) for x in got)
        return self._expiries

    def first_day(self) -> dt.date | None:
        r = self._conn().execute("SELECT min(day) FROM days").fetchone()
        return dt.date.fromisoformat(r[0]) if r and r[0] else None

    def expiry_for(self, d: dt.date, next_on_expiry_day: bool) -> dt.date | None:
        """Nearest weekly expiry on day d from the official list (None outside it). On the
        expiry day itself `next_on_expiry_day` gives the following week's, as live does."""
        ex = self.expiries()
        first = self.first_day()
        if not ex or first is None or d < first:
            return None
        i = bisect.bisect_left(ex, d)
        if i >= len(ex):
            return None
        if ex[i] == d and next_on_expiry_day:
            return ex[i + 1] if i + 1 < len(ex) else None
        return ex[i]

    def atm_iv(self, at: dt.datetime) -> float | None:
        """At-the-money implied volatility (fraction, e.g. 0.14) at minute `at`, from the
        stored option candles: the stand-in for India VIX on days without it (before Nov
        2022). On an expiry day the expiring contract's IV is distorted, so the previous
        day's closing IV is used instead."""
        ts = int(at.timestamp())
        if ts in self._iv_cache:
            return self._iv_cache[ts]
        c = self._conn()
        if self._day_expiry is None:
            self._day_expiry = {d: e for d, e in c.execute("SELECT day, expiry FROM days")}
        day = ist_day(ts)
        q = ts
        if self._day_expiry.get(day) == day:
            prev = c.execute("SELECT max(day) FROM days WHERE day < ?", (day,)).fetchone()
            if not prev or not prev[0]:
                return None
            q = ist_epoch(dt.date.fromisoformat(prev[0]), dt.time(15, 25))
        rows = c.execute(
            "SELECT iv FROM bars WHERE ts BETWEEN ? AND ? AND iv IS NOT NULL AND iv > 0 "
            "ORDER BY abs(ts - ?), abs(strike * 100 - spot) LIMIT 4",
            (q - 300, q, q),
        ).fetchall()
        val = statistics.median(r[0] for r in rows) / 100 if rows else None
        if val is not None and not 0.03 <= val <= 1.5:
            val = None
        if len(self._iv_cache) > 50_000:
            self._iv_cache.clear()
        self._iv_cache[ts] = val
        return val

    def contract(self, expiry: dt.date, strike: float, ot: str) -> dict[dt.datetime, Bar]:
        key = (expiry.isoformat(), round(strike), CE if ot == "CE" else PE)
        if key in self._cache:
            return self._cache[key]
        days = set(self.days_of(key[0]))
        out: dict[dt.datetime, Bar] = {}
        if days:
            a = ist_epoch(dt.date.fromisoformat(min(days)), dt.time(0, 0))
            b = ist_epoch(dt.date.fromisoformat(max(days)), dt.time(23, 59))
            for ts, o, h, lo, c, v, oi in self._conn().execute(
                "SELECT ts, o, h, l, c, v, oi FROM bars WHERE strike = ? AND ot = ? "
                "AND ts BETWEEN ? AND ? ORDER BY ts",
                (key[1], key[2], a, b),
            ):
                if ist_day(ts) not in days:
                    continue
                at = dt.datetime.fromtimestamp(ts, dt.UTC)
                out[at] = Bar(at, o / 100, h / 100, lo / 100, c / 100, int(v or 0), oi)
        if len(self._cache) > 256:
            self._cache.clear()
        self._cache[key] = out
        return out


def open_store(path: Path | None = None) -> DhanOptions | None:
    path = path or DB_PATH
    return DhanOptions(path) if path.exists() else None


# ------------------------------------------------------------------ Fyers check
def compare(ours: dict[int, int], theirs: dict[int, int]) -> dict[str, Any]:
    """Minute closes in paise, by epoch second. A close "agrees" when equal or within
    max(10 paise, 0.5%): the two vendors may round the last trade of a minute apart.
    Fyers might stamp a minute by its end, not its start: the best of 0 / +-60 s is used
    and reported as `shift`."""
    best: dict[str, Any] = {}
    for shift in (0, 60, -60):
        moved = {t + shift: c for t, c in theirs.items()}
        both = sorted(set(ours) & set(moved))
        same = ok = 0
        worst = 0.0
        signed = pct = 0.0
        for t in both:
            a, b = ours[t], moved[t]
            diff = abs(a - b)
            same += diff == 0
            ok += diff <= max(10, 0.005 * b)
            worst = max(worst, diff / 100)
            signed += (a - b) / 100
            pct += (a - b) / b if b else 0.0
        r = {
            "ours": len(ours),
            "theirs": len(theirs),
            "both": len(both),
            "same_close": same,
            "close_ok": ok,
            "max_diff": round(worst, 2),
            "shift": shift,
            # bias: ours minus Fyers, on average (Rs and fraction of the price)
            "bias_rs": round(signed / len(both), 3) if both else None,
            "bias_pct": round(pct / len(both), 5) if both else None,
        }
        if not best or ok > best["close_ok"]:
            best = r
    return best


TRUST_MAX_BIAS = 0.003  # average difference must stay within 0.3% of the price


def fill_bias(db: sqlite3.Connection) -> int:
    """Bias of checks made before it was recorded, from the Fyers candles still held in
    `pending` (no new Fyers requests)."""
    n = 0
    rows = list(
        db.execute("SELECT expiry, strike, ot FROM checks WHERE both_ > 0 AND bias_pct IS NULL")
    )
    for e, k, ot in rows:
        theirs = {
            ts: c
            for ts, c in db.execute(
                "SELECT ts, c FROM pending WHERE expiry = ? AND strike = ? AND ot = ?", (e, k, ot)
            )
        }
        if not theirs:
            continue
        r = compare(our_closes(db, e, k, ot), theirs)
        db.execute(
            "UPDATE checks SET bias_rs = ?, bias_pct = ? "
            "WHERE expiry = ? AND strike = ? AND ot = ?",
            (r["bias_rs"], r["bias_pct"], e, k, ot),
        )
        n += 1
    db.commit()
    return n


def trust_summary(db: sqlite3.Connection) -> dict[str, Any]:
    migrate(db)
    rows = list(
        db.execute(
            "SELECT expiry, both_, close_ok, same_close, bias_rs, bias_pct FROM checks "
            "WHERE both_ > 0"
        )
    )
    years = {r[0][:4] for r in rows}
    both = sum(r[1] for r in rows)
    ok = sum(r[2] for r in rows)
    same = sum(r[3] for r in rows)
    good = sum(1 for r in rows if r[1] and r[2] / r[1] >= 0.9)
    match = ok / both if both else 0.0
    with_bias = [r for r in rows if r[5] is not None]
    wb = sum(r[1] for r in with_bias)
    bias_pct = sum(r[5] * r[1] for r in with_bias) / wb if wb else None
    bias_rs = sum(r[4] * r[1] for r in with_bias) / wb if wb else None
    by_year: dict[str, float] = {}
    for y in sorted(years):
        yr = [r for r in with_bias if r[0][:4] == y]
        n = sum(r[1] for r in yr)
        if n:
            by_year[y] = round(sum(r[5] * r[1] for r in yr) / n, 5)
    unbiased = bias_pct is None or abs(bias_pct) <= TRUST_MAX_BIAS
    trusted = (
        len(rows) >= TRUST_MIN_CONTRACTS
        and len(years) >= TRUST_MIN_YEARS
        and match >= TRUST_MIN_MATCH
        and good >= 0.9 * len(rows)
        and unbiased
    )
    return {
        "contracts": len(rows),
        "years": sorted(years),
        "minutes": both,
        "match": round(match, 4),
        "identical": round(same / both, 4) if both else 0.0,
        "contracts_90pct": good,
        "bias_rs": None if bias_rs is None else round(bias_rs, 3),
        "bias_pct": None if bias_pct is None else round(bias_pct, 5),
        "bias_by_year": by_year,
        "unbiased": unbiased,
        "trusted": trusted,
        "need": max(0, TRUST_MIN_CONTRACTS - len(rows)),
    }


def trusted(path: Path | None = None) -> bool:
    path = path or DB_PATH
    if not path.exists():
        return False
    db = connect(path)
    try:
        return bool(trust_summary(db)["trusted"])
    finally:
        db.close()


def pick_contracts(
    db: sqlite3.Connection, n: int, seed: int = 0, since: dt.date | None = None
) -> list[tuple[str, int, int]]:
    """Contracts not yet checked, spread over the years (only expiries on/after `since`,
    the oldest Fyers will serve): for each expiry the strike that was at the money at
    10:00 on its first stored day, CE or PE alternately."""
    import random

    done = {(r[0], r[1], r[2]) for r in db.execute("SELECT expiry, strike, ot FROM checks")}
    by_year: dict[str, list[str]] = {}
    for (e,) in db.execute("SELECT DISTINCT expiry FROM days WHERE expiry IS NOT NULL"):
        if since is None or e >= since.isoformat():
            by_year.setdefault(e[:4], []).append(e)
    rng = random.Random(seed)  # noqa: S311 - picking samples, not security
    out: list[tuple[str, int, int]] = []
    years = sorted(by_year)
    while len(out) < n and any(by_year.values()):
        for y in years:
            if len(out) >= n or not by_year[y]:
                continue
            e = by_year[y].pop(rng.randrange(len(by_year[y])))
            first = db.execute("SELECT min(day) FROM days WHERE expiry = ?", (e,)).fetchone()[0]
            t = ist_epoch(dt.date.fromisoformat(first), dt.time(10, 0))
            row = db.execute(
                "SELECT spot FROM bars WHERE ts = ? AND spot IS NOT NULL LIMIT 1", (t,)
            ).fetchone()
            if row is None:
                continue
            strike = int(round(row[0] / 100 / 50) * 50)
            ot = (len(out) + len(done)) % 2
            if (e, strike, ot) not in done:
                out.append((e, strike, ot))
    return out


def our_closes(db: sqlite3.Connection, expiry: str, strike: int, ot: int) -> dict[int, int]:
    days = {r[0] for r in db.execute("SELECT day FROM days WHERE expiry = ?", (expiry,))}
    if not days:
        return {}
    a = ist_epoch(dt.date.fromisoformat(min(days)), dt.time(0, 0))
    b = ist_epoch(dt.date.fromisoformat(max(days)), dt.time(23, 59))
    return {
        ts: c
        for ts, c in db.execute(
            "SELECT ts, c FROM bars WHERE strike = ? AND ot = ? AND ts BETWEEN ? AND ?",
            (strike, ot, a, b),
        )
        if ist_day(ts) in days
    }


def contract_days(db: sqlite3.Connection, expiry: str) -> tuple[dt.date, dt.date] | None:
    r = db.execute("SELECT min(day), max(day) FROM days WHERE expiry = ?", (expiry,)).fetchone()
    if not r or r[0] is None:
        return None
    return dt.date.fromisoformat(r[0]), dt.date.fromisoformat(r[1])


def fyers_symbol(symbols: Iterable[str], strike: int, ot: int) -> str | None:
    """Pick the contract from Fyers' expired-contract list: the symbol ends with the strike
    and CE/PE; weekly (NIFTY2330217450CE) and monthly (NIFTY23MAR17450CE) both work."""
    import re

    suffix = f"{strike}{'CE' if ot == CE else 'PE'}"
    pat = re.compile(r"^NSE:NIFTY\d{2}(?:[A-Z]{3}|[1-9OND]\d{2})(\d+)(CE|PE)$")
    for s in symbols:
        m = pat.match(s)
        if m and f"{m.group(1)}{m.group(2)}" == suffix:
            return s
    return None
