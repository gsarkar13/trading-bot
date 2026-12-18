"""Day0 import (D134): next week's contract on expiry days, stored only after it matches
the trusted history on the following day."""

from __future__ import annotations

import datetime as dt
import shutil
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from app.research import day0_options as d0
from app.research import dhan_options as dh

MINUTES = 10
K = 23000


def ts_of(day: str, j: int) -> int:
    return dh.ist_epoch(dt.date.fromisoformat(day), dt.time(9, 15 + j))


def trusted(path: Path) -> None:
    """Expiries 9, 16, 23, 30 Jan 2025 (30th monthly) and 6 Feb."""
    db = dh.connect(path)
    days = {
        "2025-01-09": "2025-01-09",
        "2025-01-10": "2025-01-16",
        "2025-01-16": "2025-01-16",
        "2025-01-17": "2025-01-23",
        "2025-01-23": "2025-01-23",
        "2025-01-24": "2025-01-30",
        "2025-01-30": "2025-01-30",
        "2025-01-31": "2025-02-06",
    }
    for d, e in days.items():
        db.execute("INSERT INTO days (day, expiry) VALUES (?, ?)", (d, e))
        for j in range(MINUTES):
            for ot in (0, 1):
                c = 10000 + j if d != e else 300 + j  # the expiring contract is cheap
                db.execute(
                    "INSERT INTO bars (strike, ot, ts, o, h, l, c, v, oi, iv, spot) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (K, ot, ts_of(d, j), c, c, c, c, 1, 1000, 12.0, 2300000),
                )
    db.commit()
    db.close()


def dhan_file(path: Path, rows: list[tuple[str, int, int, float]]) -> None:
    """rows: (day, minute, ot, close)."""
    n = len(rows)
    pq.write_table(
        pa.table(
            {
                "timestamp": [ts_of(d, j) for d, j, _, _ in rows],
                "open": [c for *_, c in rows],
                "high": [c for *_, c in rows],
                "low": [c for *_, c in rows],
                "close": [c for *_, c in rows],
                "iv": [11.0] * n,
                "volume": [5] * n,
                "oi": [777] * n,
                "strike_price": [float(K)] * n,
                "spot": [23000.0] * n,
                "option_type": ["CALL" if ot == 0 else "PUT" for _, _, ot, _ in rows],
            }
        ),
        path,
    )


def upstox_file(path: Path, rows: list[tuple[str, int, int, float, str, int]]) -> None:
    """rows: (day, minute, ot, close, expiry, strike)."""
    stamp = [f"{d}T09:{15 + j:02d}:00+05:30" for d, j, *_ in rows]
    pq.write_table(
        pa.table(
            {
                "timestamp": stamp,
                "open": [r[3] for r in rows],
                "high": [r[3] for r in rows],
                "low": [r[3] for r in rows],
                "close": [r[3] for r in rows],
                "volume": [9] * len(rows),
                "oi": [555] * len(rows),
                "expiry": [r[4] for r in rows],
                "strike": [float(r[5]) for r in rows],
                "option_type": ["CE" if r[2] == 0 else "PE" for r in rows],
            }
        ),
        path,
    )


def halves(p: Path) -> list[Any]:
    h = dh.sha256(p)
    return [[h[:32], h[32:]], p.stat().st_size]


@pytest.fixture
def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    monkeypatch.setattr(d0, "MIN_COMPARED", 10)
    monkeypatch.setattr(d0, "MIN_MINUTES", 5)
    trusted(tmp_path / "main.db")
    src = tmp_path / "src"
    src.mkdir()
    both = [(j, ot) for j in range(MINUTES) for ot in (0, 1)]
    # MONTH files on 23 Jan hold the 30 Jan (monthly) contract: right on the next day
    dhan_file(
        src / "month.parquet",
        [("2025-01-23", j, ot, 150.0 + j) for j, ot in both]
        + [("2025-01-24", j, ot, (10000 + j) / 100) for j, ot in both]
        + [("2025-01-02", j, ot, 1.0) for j, ot in both],  # another day: ignored
    )
    # WEEK files on 30 Jan (monthly expiry): the next-day candles do NOT match: refused
    dhan_file(
        src / "week.parquet",
        [("2025-01-30", j, ot, 140.0 + j) for j, ot in both]
        + [("2025-01-31", j, ot, 55.0) for j, ot in both],
    )
    # Upstox on 9 Jan holds the 16 Jan contract, within 1% of the trusted history next day
    upstox_file(
        src / "upstox.parquet",
        [("2025-01-09", j, ot, 160.0 + j, "2025-01-16", K) for j, ot in both]
        + [("2025-01-09", j, ot, 1.0, "2025-01-16", K + 1500) for j, ot in both]  # far: dropped
        + [("2025-01-09", j, ot, 1.0, "2025-01-09", K) for j, ot in both]  # expiring: ignored
        + [("2025-01-10", j, ot, (10000 + j) / 100 * 1.004, "2025-01-16", K) for j, ot in both],
    )
    man = {
        "dhan": {
            "repo": "a/b",
            "revision": "r",
            "files": {
                "NIFTY/MONTH/ATM_CE.parquet": halves(src / "month.parquet"),
                "NIFTY/WEEK/ATM_CE.parquet": halves(src / "week.parquet"),
            },
        },
        "upstox": {
            "repo": "c/d",
            "revision": "r",
            "files": {"upstox.parquet": halves(src / "upstox.parquet")},
        },
    }
    local = {
        "NIFTY/MONTH/ATM_CE.parquet": src / "month.parquet",
        "NIFTY/WEEK/ATM_CE.parquet": src / "week.parquet",
        "upstox.parquet": src / "upstox.parquet",
    }
    asked: list[str] = []

    def get(url: str, dest: Path) -> None:
        asked.append(url)
        name = url.split("/resolve/r/")[1]
        shutil.copy(local[name], dest)

    return {"tmp": tmp_path, "man": man, "get": get, "asked": asked}


def test_plan_names_which_files_hold_next_week(setup: dict[str, Any]) -> None:
    import sqlite3

    ps = {p.day: p for p in d0.plan(sqlite3.connect(setup["tmp"] / "main.db"))}
    assert (ps["2025-01-23"].expiry, ps["2025-01-23"].kind) == ("2025-01-30", "MONTH")
    assert (ps["2025-01-30"].expiry, ps["2025-01-30"].kind) == ("2025-02-06", "WEEK")
    assert ps["2025-01-09"].kind is None and ps["2025-01-09"].check_day == "2025-01-10"


def test_import_keeps_only_days_that_match_the_trusted_history(setup: dict[str, Any]) -> None:
    tmp = setup["tmp"]
    out = d0.run(
        tmp / "main.db",
        tmp / "day0.db",
        tmp / "cache",
        setup["get"],
        log=lambda s: None,
        man=setup["man"],
    )
    assert out["new"] == {"2025-01-23": "dhan-month", "2025-01-09": "upstox"}
    assert "match" in out["rejected"]["2025-01-30"]
    assert out["stored"] == 2 and out["expiry_days"] == 4 and out["without_data"] == 2
    assert all("/resolve/r/" in u for u in setup["asked"])  # pinned revision only
    store = d0.open_day0(tmp / "day0.db")
    assert store is not None
    ce = store.contract(dt.date(2025, 1, 30), K, "CE")
    assert len(ce) == MINUTES and {b.ts.astimezone(dh.IST).date() for b in ce.values()} == {
        dt.date(2025, 1, 23)
    }
    assert min(b.close for b in ce.values()) == 150.0  # next week's, not the expiring 3.00
    up = store.contract(dt.date(2025, 1, 16), K, "PE")
    assert len(up) == MINUTES and min(b.close for b in up.values()) == 160.0
    assert store.contract(dt.date(2025, 1, 16), K + 1500, "CE") == {}  # outside ATM +/- 10
    assert d0.stored_days(tmp / "day0.db") == {
        "2025-01-09": "2025-01-16",
        "2025-01-23": "2025-01-30",
    }
    # a second run finds everything stored and downloads only for the days still missing
    again = d0.run(
        tmp / "main.db",
        tmp / "day0.db",
        tmp / "cache",
        setup["get"],
        log=lambda s: None,
        man=setup["man"],
    )
    assert again["new"] == {} and again["stored"] == 2


def test_a_file_with_the_wrong_hash_is_refused(setup: dict[str, Any], tmp_path: Path) -> None:
    def bad(url: str, dest: Path) -> None:
        dest.write_bytes(b"not the pinned file")

    with pytest.raises(ValueError, match="refused"):
        d0.fetch("a/b", "r", "x.parquet", "0" * 64, 19, tmp_path / "c", bad)
    assert not list((tmp_path / "c").rglob("*.part"))


def test_retries_when_rate_limited() -> None:
    import urllib.error
    from email.message import Message

    calls: list[float] = []
    real = d0.urllib.request.urlopen

    def fake(req: Any, timeout: float) -> Any:
        raise urllib.error.HTTPError("u", 429, "Too Many Requests", Message(), None)

    d0.urllib.request.urlopen = fake  # type: ignore[assignment]
    try:
        with pytest.raises(urllib.error.HTTPError):
            d0.download("https://x", Path("/dev/null"), tries=3, sleep=calls.append)
    finally:
        d0.urllib.request.urlopen = real  # type: ignore[assignment]
    assert calls == [15.0, 30.0]


def test_next_week_on_every_day(setup: dict[str, Any]) -> None:
    import sqlite3

    tmp = setup["tmp"]
    ps = {p.day: p for p in d0.plan(sqlite3.connect(tmp / "main.db"), every_day=True)}
    # every trading day gets the week after its nearest contract, checked on the first
    # day that contract is the nearest (D152)
    assert (ps["2025-01-10"].expiry, ps["2025-01-10"].check_day) == ("2025-01-23", "2025-01-17")
    assert (ps["2025-01-17"].expiry, ps["2025-01-17"].kind) == ("2025-01-30", "MONTH")
    assert (ps["2025-01-24"].expiry, ps["2025-01-24"].kind) == ("2025-02-06", "WEEK")
    assert len(ps) == 7 and "2025-01-31" not in ps  # nothing after 6 Feb to check against
    out = d0.run(
        tmp / "main.db",
        tmp / "next.db",
        tmp / "cache",
        setup["get"],
        log=lambda s: None,
        man=setup["man"],
        every_day=True,
    )
    assert out["new"] == {"2025-01-23": "dhan-month", "2025-01-09": "upstox"}
    assert "minutes" in out["rejected"]["2025-01-17"]  # no candles that day in the file
    assert out["expiry_days"] == 7 and out["stored"] == 2
    nxt = d0.open_next(tmp / "next.db")
    assert nxt is not None and len(nxt.contract(dt.date(2025, 1, 30), K, "CE")) == MINUTES
