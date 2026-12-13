"""Weekly expiry rule across the Thursday -> Tuesday switch (D125)."""

from __future__ import annotations

import datetime as dt

from app.config.loader import REPO_ROOT
from app.research.contracts import ExpiryCalendar, load_specs


def cal() -> ExpiryCalendar:
    spec = load_specs(REPO_ROOT / "config" / "contracts.yaml")["NIFTY"]
    a = dt.date(2025, 8, 1)
    days = [a + dt.timedelta(i) for i in range(60)]
    return ExpiryCalendar(spec, [d for d in days if d.weekday() < 5])


def test_thursday_until_august_2025() -> None:
    assert cal().next_weekly(dt.date(2025, 8, 25)) == dt.date(2025, 8, 28)
    assert cal().next_weekly(dt.date(2025, 8, 28)) == dt.date(2025, 8, 28)


def test_after_last_thursday_the_next_is_a_tuesday() -> None:
    # the old rule picked Thu 4 Sep here; contracts expiring from 1 Sep are Tuesdays
    assert cal().next_weekly(dt.date(2025, 8, 29)) == dt.date(2025, 9, 2)
    assert cal().next_weekly(dt.date(2025, 9, 3)) == dt.date(2025, 9, 9)
