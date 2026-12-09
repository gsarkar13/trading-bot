"""How good was the day's market data? (D104)

    sudo algo-tool data_compare                 # today
    sudo algo-tool data_compare --date 2026-12-09

For NIFTY, BANKNIFTY, India VIX and the two front futures it compares, minute by minute
inside the session (09:15-15:29 IST):
  1. Flattrade's official 1-minute history  vs  Fyers' official history (if downloaded:
     after a Fyers login, `algo-tool backfill --from <day> --to <day>`)  -> accuracy
  2. candles the server built from the live feed  vs  the official history of the same
     broker  -> did the feed miss or distort anything
and, from the stored raw ticks, how late they arrived (receive time - exchange time).
Read-only. Prints a short table and writes reports/compare/<date>.json.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import statistics
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, text

from app.core.timeutil import IST, in_session, to_ist
from app.data.bars import Bar
from app.data.store import load_bars

SERIES = ("INDEX|NIFTY", "INDEX|BANKNIFTY", "INDEX|INDIAVIX", "FUTC|NIFTY", "FUTC|BANKNIFTY")
PAIRS = (
    ("flattrade_hist", "fyers_hist", "Flattrade vs Fyers (official minutes)"),
    ("flattrade_ws", "flattrade_hist", "Flattrade live-built vs Flattrade official"),
    ("fyers_ws", "fyers_hist", "Fyers live-built vs Fyers official"),
)
SESSION_MINUTES = 375  # 09:15 .. 15:29


def _session(bars: Sequence[Bar], day: dt.date) -> dict[dt.datetime, Bar]:
    return {b.ts: b for b in bars if to_ist(b.ts).date() == day and in_session(b.ts)}


def compare(a: dict[dt.datetime, Bar], b: dict[dt.datetime, Bar], tick: float) -> dict[str, Any]:
    """Minute-by-minute difference of two candle series (a is checked against b)."""
    common = sorted(set(a) & set(b))
    only_a = sorted(set(a) - set(b))
    only_b = sorted(set(b) - set(a))
    out: dict[str, Any] = {
        "minutes_a": len(a),
        "minutes_b": len(b),
        "common": len(common),
        "missing_in_a": [f"{to_ist(t):%H:%M}" for t in only_b][:20],
        "missing_in_a_count": len(only_b),
        "extra_in_a_count": len(only_a),
    }
    if not common:
        return out
    dc = [abs(a[t].close - b[t].close) for t in common]
    dh = [abs(a[t].high - b[t].high) for t in common]
    dl = [abs(a[t].low - b[t].low) for t in common]
    do = [abs(a[t].open - b[t].open) for t in common]
    worst = max(common, key=lambda t: abs(a[t].close - b[t].close))
    out.update(
        {
            "close_equal_pct": round(100 * sum(d <= tick / 2 for d in dc) / len(dc), 1),
            "ohlc_equal_pct": round(
                100 * sum(max(x) <= tick / 2 for x in zip(dc, dh, dl, do, strict=True)) / len(dc),
                1,
            ),
            "close_diff_mean": round(statistics.fmean(dc), 3),
            "close_diff_max": round(max(dc), 2),
            "high_diff_max": round(max(dh), 2),
            "low_diff_max": round(max(dl), 2),
            "worst_minute": f"{to_ist(worst):%H:%M}",
            "worst_closes": [a[worst].close, b[worst].close],
        }
    )
    va, vb = sum(a[t].volume for t in common), sum(b[t].volume for t in common)
    if va and vb:
        out["volume_ratio"] = round(va / vb, 3)
    return out


def tick_delays(engine: Engine, day: dt.date, key: str) -> dict[str, Any]:
    """Receive time minus exchange time of the day's stored ticks, in seconds."""
    a = dt.datetime.combine(day, dt.time(9, 15), IST).astimezone(dt.UTC).replace(tzinfo=None)
    b = dt.datetime.combine(day, dt.time(15, 30), IST).astimezone(dt.UTC).replace(tzinfo=None)
    q = text(
        "SELECT exchange_ts, received_ts, source FROM ticks WHERE instrument_key = :k "
        "AND exchange_ts >= :a AND exchange_ts < :b"
    )
    delays: list[float] = []
    sources: set[str] = set()
    gaps = 0
    last: dt.datetime | None = None
    with engine.connect() as c:
        for ex, rc, src in c.execute(q, {"k": key, "a": a.isoformat(" "), "b": b.isoformat(" ")}):
            ex = ex if isinstance(ex, dt.datetime) else dt.datetime.fromisoformat(str(ex))
            rc = rc if isinstance(rc, dt.datetime) else dt.datetime.fromisoformat(str(rc))
            delays.append((rc - ex).total_seconds())
            sources.add(str(src))
            if last is not None and (ex - last).total_seconds() > 60:
                gaps += 1
            last = ex
    if not delays:
        return {"ticks": 0}
    s = sorted(delays)
    return {
        "ticks": len(s),
        "source": sorted(sources),
        "delay_median_s": round(s[len(s) // 2], 2),
        "delay_p95_s": round(s[int(len(s) * 0.95)], 2),
        "delay_max_s": round(s[-1], 2),
        "silences_over_60s": gaps,
    }


def daily_closes(engine: Engine, day: dt.date) -> dict[str, dict[str, float | None]]:
    """Each broker's stored daily close next to the last 1-minute close (D106): pivot,
    CPR and Camarilla levels are built on the daily close."""
    out: dict[str, dict[str, float | None]] = {}
    for key in ("INDEX|NIFTY", "INDEX|BANKNIFTY"):
        row: dict[str, float | None] = {}
        for src in ("fyers_hist", "flattrade_hist"):
            d = [
                b for b in load_bars(engine, key, "1d", src, day, day) if to_ist(b.ts).date() == day
            ]
            row[src] = d[-1].close if d else None
        m = _session(load_bars(engine, key, "1m", ("fyers_hist", "flattrade_hist"), day, day), day)
        row["last_minute"] = m[max(m)].close if m else None
        out[key] = row
    return out


def run(engine: Engine, day: dt.date) -> dict[str, Any]:
    report: dict[str, Any] = {"date": day.isoformat(), "pairs": {}, "ticks": {}}
    for sa, sb, title in PAIRS:
        rows: dict[str, Any] = {}
        for key in SERIES:
            tick = 0.01 if "INDIAVIX" in key else (0.1 if key.startswith("FUTC") else 0.05)
            if key == "FUTC|BANKNIFTY":
                tick = 0.2
            a = _session(load_bars(engine, key, "1m", sa, day, day), day)
            b = _session(load_bars(engine, key, "1m", sb, day, day), day)
            if a and b:
                rows[key] = compare(a, b, tick)
            elif a or b:
                rows[key] = {"minutes_a": len(a), "minutes_b": len(b), "common": 0}
        if rows:
            report["pairs"][title] = rows
    for key in ("INDEX|NIFTY", "INDEX|BANKNIFTY", "INDEX|INDIAVIX"):
        report["ticks"][key] = tick_delays(engine, day, key)
    report["daily_close"] = daily_closes(engine, day)
    return report


def show(report: dict[str, Any]) -> None:
    print(f"Market data check for {report['date']} (session 09:15-15:29 = {SESSION_MINUTES} min)")
    if not report["pairs"]:
        print("  no candles stored for this day")
    for title, rows in report["pairs"].items():
        print(f"\n== {title}")
        for key, r in rows.items():
            if not r.get("common"):
                print(f"  {key:16} only one side: {r.get('minutes_a')} vs {r.get('minutes_b')}")
                continue
            miss = r["missing_in_a_count"]
            print(
                f"  {key:16} minutes {r['minutes_a']}/{r['minutes_b']}"
                f"  same close {r['close_equal_pct']}%  same OHLC {r['ohlc_equal_pct']}%"
                f"  close diff avg {r['close_diff_mean']} max {r['close_diff_max']}"
                f" ({r['worst_minute']})"
                + (f"  missing {miss}: {', '.join(r['missing_in_a'][:5])}" if miss else "")
                + (f"  volume ratio {r['volume_ratio']}" if "volume_ratio" in r else "")
            )
    print("\n== Live feed timing (receive - exchange time)")
    for key, t in report["ticks"].items():
        if not t.get("ticks"):
            print(f"  {key:16} no stored ticks")
            continue
        print(
            f"  {key:16} {t['ticks']} ticks  median {t['delay_median_s']} s"
            f"  95% {t['delay_p95_s']} s  max {t['delay_max_s']} s"
            f"  silences >60 s: {t['silences_over_60s']}"
        )
    print("\n== Daily close (pivots, CPR and Camarilla are built on it)")
    for key, r in report.get("daily_close", {}).items():
        print(
            f"  {key:16} Fyers {r['fyers_hist']}  Flattrade {r['flattrade_hist']}"
            f"  last minute {r['last_minute']}"
        )
    if not any("Fyers (official" in k or "vs Fyers" in k for k in report["pairs"]):
        print(
            "\nFor the Flattrade vs Fyers accuracy line: log in to Fyers (after 15:45 is fine),"
            f"\nthen: sudo algo-tool backfill --from {report['date']} --to {report['date']}"
            "\nand run this again."
        )


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - reads the server DB
    from app.config.loader import load_config
    from app.db.session import make_engine

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--date", type=dt.date.fromisoformat, default=dt.datetime.now(IST).date())
    a = ap.parse_args(argv)
    cfg = load_config()
    engine = make_engine(cfg.database.url, cfg.database.sqlite_busy_timeout_ms)
    report = run(engine, a.date)
    show(report)
    out = Path("reports") / "compare"
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{a.date}.json").write_text(json.dumps(report, indent=1, default=str), "utf-8")
    print(f"\nWritten: reports/compare/{a.date}.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
