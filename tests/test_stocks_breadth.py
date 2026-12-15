"""Stock minutes import and the breadth / lead-lag study (D138)."""

from __future__ import annotations

import datetime as dt
import shutil
from array import array
from pathlib import Path
from typing import Any

import pytest

from app.core.timeutil import IST
from app.data.bars import Bar
from app.research import day0_options as d0
from app.research import stocks as st
from app.research.miner import breadth
from app.research.miner import data as md

D = dt.date(2024, 1, 2)


def csv_text(rows: list[tuple[str, float]]) -> str:
    return "date,open,high,low,close,volume\n" + "".join(
        f"{t},{c},{c},{c},{c},10\n" for t, c in rows
    )


def ep(t: str) -> int:
    return int(dt.datetime.fromisoformat(t).replace(tzinfo=IST).timestamp())


def test_rows_keep_session_minutes_from_the_start_date() -> None:
    text = csv_text(
        [
            ("2021-10-29 09:15:00", 1.0),
            ("2024-01-02 09:14:00", 2.0),
            ("2024-01-02 09:15:00", 3.0),
            ("2024-01-02 15:29:00", 4.5),
            ("2024-01-02 15:30:00", 5.0),
            ("2024-01-02 10:00:00", 0.0),
        ]
    )
    got = list(st.rows(iter(text.splitlines(keepends=True))))
    assert got == [(ep("2024-01-02 09:15:00"), 300, 10), (ep("2024-01-02 15:29:00"), 450, 10)]


def make(tmp: Path, nifty_ok: bool) -> tuple[dict[str, Any], Any]:
    src = tmp / "src"
    src.mkdir()
    mins = [f"2024-01-02 09:{15 + j}:00" for j in range(40)]
    (src / "n.csv").write_text(csv_text([(t, 21000 + j) for j, t in enumerate(mins)]))
    (src / "h.csv").write_text(csv_text([(t, 1600 + j) for j, t in enumerate(mins)]))

    def entry(name: str) -> list[Any]:
        h = d0.sha256(src / name)
        return [name, [h[:32], h[32:]], (src / name).stat().st_size]

    man = {
        "repo": "a/b",
        "revision": "r",
        "files": {"NIFTY": entry("n.csv"), "HDFCBANK": entry("h.csv")},
    }

    def get(url: str, dest: Path) -> None:
        shutil.copy(src / url.rsplit("/", 1)[1], dest)

    trusted = {ep(t): 21000.0 + j + (0 if nifty_ok else 50) for j, t in enumerate(mins)}
    return man, (get, trusted)


def test_import_checks_nifty_first(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(st, "MIN_COMPARED", 10)
    man, (get, trusted) = make(tmp_path, nifty_ok=False)
    with pytest.raises(ValueError, match="nothing stored"):
        st.run(trusted, tmp_path / "s.db", tmp_path / "c", get, log=lambda s: None, man=man)
    (tmp_path / "ok").mkdir()
    man, (get, trusted) = make(tmp_path / "ok", nifty_ok=True)
    out = st.run(trusted, tmp_path / "s2.db", tmp_path / "c2", get, log=lambda s: None, man=man)
    assert out["nifty_check"]["within_0.02pct"] == 1.0 and out["stored_now"] == {"HDFCBANK": 40}
    ts = [dt.datetime.fromtimestamp(ep(f"2024-01-02 09:{15 + j}:00"), dt.UTC) for j in range(42)]
    px = st.aligned(ts, tmp_path / "s2.db")
    assert px["HDFCBANK"][0] == 1600 and px["HDFCBANK"][41] == 1639  # carried forward


def test_breadth_features_use_only_the_past() -> None:
    t0 = dt.datetime.combine(D, dt.time(9, 15), IST)
    bars = [
        Bar(
            t0 + dt.timedelta(minutes=j),
            100 + j * 0.01,
            100 + j * 0.01,
            100 + j * 0.01,
            100 + j * 0.01,
        )
        for j in range(375)
    ]
    data = md.build(bars, [D], {}, {})
    up = array("f", [100.0 + j * 0.1 for j in range(375)])
    down = array("f", [200.0 - j * 0.1 for j in range(375)])
    stocks = {f"U{k}": up for k in range(20)} | {f"D{k}": down for k in range(10)}
    stocks |= {h: up for h in ("HDFCBANK", "ICICIBANK", "RELIANCE", "INFY", "BHARTIARTL", "LT")}
    i = 60  # 10:15
    f = breadth.slot_features(data, stocks, 0, i)
    assert f["adv15"] == pytest.approx(26 / 36) and f["advday"] == pytest.approx(26 / 36)
    heavy5 = (up[59] / up[54] - 1) * 100
    idx5 = (data.m.c[59] / data.m.c[54] - 1) * 100
    assert f["lead5"] == pytest.approx(heavy5 - idx5, rel=1e-4)
    later = {k: array("f", list(v[:60]) + [1.0] * 315) for k, v in stocks.items()}
    assert breadth.slot_features(data, later, 0, i) == f  # the entry minute on is not read
    assert breadth.slot_features(data, {"A": up}, 0, i) == {}  # too few stocks


def test_breadth_counts_only_members_of_the_day() -> None:
    """Codex on PR #85: a stock counts only while it was in NIFTY 50."""
    assert st.member("TRENT", dt.date(2024, 9, 30)) and not st.member("TRENT", dt.date(2024, 9, 27))
    assert st.member("BPCL", dt.date(2025, 3, 27)) and not st.member("BPCL", dt.date(2025, 3, 28))
    assert st.member("HDFCBANK", dt.date(2021, 11, 1))
    t0 = dt.datetime.combine(D, dt.time(9, 15), IST)
    bars = [
        Bar(
            t0 + dt.timedelta(minutes=j),
            100 + j * 0.01,
            100 + j * 0.01,
            100 + j * 0.01,
            100 + j * 0.01,
        )
        for j in range(375)
    ]
    data = md.build(bars, [D], {}, {})  # 2 Jan 2024
    up = array("f", [100.0 + j * 0.1 for j in range(375)])
    down = array("f", [200.0 - j * 0.1 for j in range(375)])
    stocks = {f"U{k}": up for k in range(30)} | {"TRENT": down, "BEL": down, "JIOFIN": down}
    f = breadth.slot_features(data, stocks, 0, 60)
    assert f["adv15"] == 1.0  # the three later members are left out in Jan 2024
