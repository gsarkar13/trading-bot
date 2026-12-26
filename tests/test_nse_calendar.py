"""D170: the 2027 NSE calendar and the holiday notices built from it."""

from __future__ import annotations

import asyncio
import datetime as dt
from pathlib import Path

from sqlalchemy import Engine

from app.config.loader import REPO_ROOT
from app.core import nse_calendar as cal
from app.core.timeutil import IST
from app.services.recorder import calendar_problem, is_trading_day
from tests.engine_harness import Clock
from tests.test_watchdog import FakeLink, wd

CAL = REPO_ROOT / "config" / "calendar"
D = dt.date


def test_2027_file_is_verified_and_lists_ten_weekday_holidays() -> None:
    assert calendar_problem(D(2027, 1, 4), CAL) is None
    hols = [
        d for d in (D(2027, 1, 1) + dt.timedelta(days=i) for i in range(365)) if cal.holiday(CAL, d)
    ]
    assert len(hols) == 10 and all(d.weekday() < 5 for d in hols)
    assert is_trading_day(D(2027, 1, 26), CAL) == (False, "NSE holiday (calendar file)")
    assert is_trading_day(D(2027, 2, 19), CAL)[0]  # settlement holiday: trading open


def test_eve_notice_covers_the_long_weekend() -> None:
    t = cal.eve_notice(CAL, D(2027, 3, 19))  # Fri before Holi (Mon 22 Mar)
    assert t and "Sat 20 Mar - Mon 22 Mar" in t and "Holi" in t and "Tue 23 Mar" in t
    t = cal.eve_notice(CAL, D(2027, 4, 13))  # two holidays in a row
    assert t and "Wed 14 Apr - Thu 15 Apr" in t and "Ram Navami" in t and "Fri 16 Apr" in t
    assert cal.eve_notice(CAL, D(2027, 3, 16)) is None  # ordinary Tuesday
    assert cal.eve_notice(CAL, D(2027, 3, 20)) is None  # weekend: not sent


def test_muhurat_and_settlement_notes() -> None:
    t = cal.eve_notice(CAL, D(2027, 10, 28))
    assert t and "Diwali" in t and "Muhurat trading" in t and "Mon 01 Nov" in t
    s = cal.eve_notice(CAL, D(2027, 2, 18))
    assert s and "settlement holiday" in s and "trading is open" in s


def test_day_notice_on_the_holiday_only() -> None:
    t = cal.day_notice(CAL, D(2027, 1, 26))
    assert t and "Republic Day" in t and "Wed 27 Jan" in t
    assert cal.day_notice(CAL, D(2027, 1, 27)) is None
    assert cal.day_notice(CAL, D(2027, 3, 6)) is None  # a weekend holiday: nothing to say


def test_watchdog_sends_each_notice_once(migrated_engine: Engine, tmp_path: Path) -> None:
    clock = Clock(dt.datetime(2027, 3, 19, 17, 0, tzinfo=IST))
    w, tg = wd(migrated_engine, tmp_path, FakeLink(), clock, calendar_dir=CAL)

    async def go() -> None:
        await w.holiday_notices()
        assert not any("holiday" in t.lower() for _, t in tg.sent)  # 17:00: too early
        clock.t = dt.datetime(2027, 3, 19, 18, 5, tzinfo=IST)
        await w.holiday_notices()
        await w.holiday_notices()
        assert sum("Market holiday ahead" in t for _, t in tg.sent) == 1
        clock.t = dt.datetime(2027, 3, 22, 8, 50, tzinfo=IST)
        await w.holiday_notices()
        assert sum("Today Mon 22 Mar: NSE holiday (Holi)" in t for _, t in tg.sent) == 1

    asyncio.run(go())


def test_watchdog_persists_holiday_notices_across_restarts(
    migrated_engine: Engine, tmp_path: Path
) -> None:
    clock = Clock(dt.datetime(2027, 3, 19, 18, 5, tzinfo=IST))
    w1, tg1 = wd(migrated_engine, tmp_path, FakeLink(), clock, calendar_dir=CAL)

    async def go() -> None:
        await w1.holiday_notices()
        assert sum("Market holiday ahead" in t for _, t in tg1.sent) == 1

        # Restarted watchdog on the same data dir must not re-send the eve notice.
        w2, tg2 = wd(migrated_engine, tmp_path, FakeLink(), clock, calendar_dir=CAL)
        await w2.holiday_notices()
        assert not tg2.sent

        # Holiday morning notice is sent once and survives restarts.
        clock.t = dt.datetime(2027, 3, 22, 8, 50, tzinfo=IST)
        await w2.holiday_notices()
        assert sum("Today Mon 22 Mar: NSE holiday (Holi)" in t for _, t in tg2.sent) == 1

        w3, tg3 = wd(migrated_engine, tmp_path, FakeLink(), clock, calendar_dir=CAL)
        await w3.holiday_notices()
        assert not tg3.sent

    asyncio.run(go())


def test_holiday_day_notice_skipped_after_afternoon_cutoff(
    migrated_engine: Engine, tmp_path: Path
) -> None:
    clock = Clock(dt.datetime(2027, 1, 26, 15, 5, tzinfo=IST))
    w, tg = wd(migrated_engine, tmp_path, FakeLink(), clock, calendar_dir=CAL)
    asyncio.run(w.holiday_notices())
    assert not tg.sent


def test_corrupt_holiday_notice_state_is_ignored(migrated_engine: Engine, tmp_path: Path) -> None:
    (tmp_path / "holiday_notices.json").write_text("{not-json", encoding="utf-8")
    clock = Clock(dt.datetime(2027, 1, 26, 8, 50, tzinfo=IST))
    w, tg = wd(migrated_engine, tmp_path, FakeLink(), clock, calendar_dir=CAL)
    asyncio.run(w.holiday_notices())
    assert sum("Today Tue 26 Jan: NSE holiday (Republic Day)" in t for _, t in tg.sent) == 1


def test_update_script_allows_nse_holidays_only() -> None:
    import shutil
    import subprocess

    if not shutil.which("bash"):
        return  # a Windows PC without bash
    script = (REPO_ROOT / "deploy" / "update.sh").read_text(encoding="utf-8")
    start = script.index("nse_holiday() {")
    fn = script[start : script.index("\n}\n", start) + 3]
    for day, want in (("2026-12-25", 0), ("2027-01-26", 0), ("2027-02-19", 1), ("2027-01-27", 1)):
        r = subprocess.run(  # noqa: S603
            ["bash", "-c", f'REPO="{REPO_ROOT}"\n{fn}\nnse_holiday {day}'],  # noqa: S607
            capture_output=True,
        )
        assert r.returncode == want, day


def test_month_entries_include_holidays_weekends_special_and_settlement() -> None:
    dec26 = cal.month_entries(CAL, 2026, 12)
    assert dec26 == {"2026-12-25": {"kind": "holiday", "name": "Christmas"}}

    feb27 = cal.month_entries(CAL, 2027, 2)
    assert feb27["2027-02-19"] == {
        "kind": "settlement",
        "name": "Chhatrapati Shivaji Maharaj Jayanti",
    }

    oct27 = cal.month_entries(CAL, 2027, 10)
    assert oct27["2027-10-02"] == {"kind": "weekend_holiday", "name": "Mahatma Gandhi Jayanti"}
    assert oct27["2027-10-29"] == {
        "kind": "holiday",
        "name": "Diwali Laxmi Pujan",
        "special": "Muhurat trading",
    }


def test_calendar_api_returns_month_entries_and_validates_month(migrated_engine: Engine) -> None:
    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient

    from app.api.history import register_history

    def who(_req: Request) -> str:
        return "tester"

    app = FastAPI()
    app.dependency_overrides[who] = lambda: "tester"
    register_history(app, migrated_engine, who)
    client = TestClient(app)

    r = client.get("/api/calendar?month=2026-12")
    assert r.status_code == 200
    assert r.json() == {
        "month": "2026-12",
        "days": {"2026-12-25": {"kind": "holiday", "name": "Christmas"}},
    }
    assert client.get("/api/calendar?month=2026-13").status_code == 400
    assert client.get("/api/calendar?month=bad").status_code == 400
