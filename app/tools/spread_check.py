"""How wide is the real NIFTY option spread? (D143)

    sudo algo-tool spread_check              # every day in the per-second archive
    sudo algo-tool spread_check --days 5     # the last 5 archived days

The research studies charge every option trade half a point of spread plus one tick of
slippage on each side (Rs 71.5 per lot round trip, on top of the charges). This reads what
the market actually quoted, from the per-second archive the engine records (D115): at the
end of every minute 09:30-15:00, the at-the-money call and put of the weekly contract the
studies trade (the nearest expiry after that day). It reports the half-spread (half of
ask - bid) and how often a whole lot sat at the best price.

Read-only and light (a few MB per day). Writes reports/spread/spread_<from>_<to>.json; the
`--half-spread` value it suggests goes to `python -m app.tools.mine` on the laptop.
"""

from __future__ import annotations

import argparse
import datetime as dt
import gzip
import json
import statistics
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from app.research.tickarchive import KINDS, Row, day_path, read_day, stored_days

LOT = 65
STEP = 50  # NIFTY strike step
FROM_SEC = 9 * 3600 + 30 * 60  # 09:30
TO_SEC = 15 * 3600  # 15:00
SPOT = "INDEX|NIFTY"
# A quote stands until it changes, but not across a gap in the archive (paused, feed lost):
# the index and an at-the-money weekly change every second or two in market hours, so a
# value older than this is stale, not unchanged
MAX_AGE = 120
BUCKETS = (
    ("09:30-10:00", 9 * 3600 + 30 * 60, 10 * 3600),
    ("10:00-11:00", 10 * 3600, 11 * 3600),
    ("11:00-13:00", 11 * 3600, 13 * 3600),
    ("13:00-14:00", 13 * 3600, 14 * 3600),
    ("14:00-15:00", 14 * 3600, 15 * 3600),
)

Quote = tuple[int, int, int | None, int | None]  # bid, ask (paise), bid qty, ask qty


def section_keys(path: Path) -> set[str]:
    """Instrument keys present in one archive file."""
    out: set[str] = set()
    with gzip.open(path, "rt", encoding="ascii") as f:
        for line in f:
            if line.startswith("#"):
                out.add(line[1:].strip())
    return out


def option_expiries(keys: set[str]) -> list[dt.date]:
    out: set[dt.date] = set()
    for k in keys:
        p = k.split("|")
        if len(p) == 5 and p[0] == "OPT" and p[1] == "NIFTY":
            try:
                out.add(dt.date.fromisoformat(p[2]))
            except ValueError:
                continue
    return sorted(out)


def seconds(r: Row, tcol: str) -> int | None:
    t = r.get(tcol)
    if t is None:
        return None
    return t // 1000 if tcol == "ms" else t


def at_minutes(rows: list[Row], tcol: str, field: str) -> dict[int, int]:
    """Last value of `field` at the end of every minute FROM_SEC..TO_SEC, if fresh."""
    out: dict[int, int] = {}
    i, last, at = 0, None, 0
    for m in range(FROM_SEC + 59, TO_SEC, 60):
        while i < len(rows):
            s = seconds(rows[i], tcol)
            if s is None or s > m:
                break
            v = rows[i].get(field)
            if v is not None:
                last, at = v, s
            i += 1
        if last is not None and m - at <= MAX_AGE:
            out[m] = last
    return out


def quotes_at_minutes(rows: list[Row], tcol: str) -> dict[int, Quote]:
    """Last full bid/ask quote at the end of every minute, if fresh (see MAX_AGE)."""
    out: dict[int, Quote] = {}
    i, at = 0, 0
    last: Quote | None = None
    for m in range(FROM_SEC + 59, TO_SEC, 60):
        while i < len(rows):
            s = seconds(rows[i], tcol)
            if s is None or s > m:
                break
            r = rows[i]
            b, a = r.get("bid"), r.get("ask")
            if b is not None and a is not None:
                last, at = (b, a, r.get("bq"), r.get("aq")), s
            i += 1
        if last is not None and m - at <= MAX_AGE:
            out[m] = last
    return out


def day_samples(root: Path, day: dt.date) -> dict[str, Any] | None:
    """Half-spreads (rupees) of the ATM call and put at every minute of one archived day."""
    kind = "sec" if day_path(root, "sec", day).exists() else "raw"
    path = day_path(root, kind, day)
    if not path.exists():
        return None
    tcol = KINDS[kind][0][0]
    keys = section_keys(path)
    later = [e for e in option_expiries(keys) if e > day]
    if SPOT not in keys or not later:
        return None
    expiry = later[0]
    spot = at_minutes(read_day(root, day, kind, {SPOT}).get(SPOT, []), tcol, "ltp")
    atm = {m: round(p / 100 / STEP) * STEP for m, p in spot.items()}
    wanted = {
        f"OPT|NIFTY|{expiry.isoformat()}|{k}|{side}"
        for k in set(atm.values())
        for side in ("CE", "PE")
    }
    book = {k: quotes_at_minutes(v, tcol) for k, v in read_day(root, day, kind, wanted).items()}
    rows: list[tuple[int, float, bool]] = []  # (minute, half-spread Rs, a lot at the best ask)
    for m, k in sorted(atm.items()):
        for side in ("CE", "PE"):
            q = book.get(f"OPT|NIFTY|{expiry.isoformat()}|{k}|{side}", {}).get(m)
            if q is None:
                continue
            bid, ask, _bq, aq = q
            if bid <= 0 or ask <= bid or (ask - bid) > 0.2 * (ask + bid) / 2:
                continue  # empty or broken book
            rows.append((m, (ask - bid) / 200, aq is not None and aq >= LOT))
    return {
        "day": day,
        "kind": kind,
        "expiry": expiry,
        "expiry_day": day in option_expiries(keys),
        "minutes": len(range(FROM_SEC + 59, TO_SEC, 60)),
        "rows": rows,
    }


def pct(xs: Sequence[float], q: float) -> float:
    s = sorted(xs)
    return s[min(len(s) - 1, int(q * len(s)))]


def summary(hs: Sequence[float], lot_ok: Sequence[bool]) -> dict[str, Any]:
    return {
        "samples": len(hs),
        "half_spread_median": round(statistics.median(hs), 3),
        "half_spread_p75": round(pct(hs, 0.75), 3),
        "half_spread_p90": round(pct(hs, 0.90), 3),
        "lot_at_best_ask_pct": round(100 * sum(lot_ok) / len(lot_ok), 1),
    }


def round_trip(half: float, slip: float) -> float:
    """Spread + slippage cost of one lot bought and sold (Rs), charges not included."""
    return round(2 * (half + slip) * LOT, 1)


def main(argv: list[str] | None = None) -> int:
    from app.config.loader import REPO_ROOT, load_config

    ap = argparse.ArgumentParser(prog="algo-tool spread_check", description=__doc__)
    ap.add_argument("--days", type=int, default=0, help="only the last N archived days")
    a = ap.parse_args(argv)
    cfg = load_config()
    root = Path(cfg.archive.dir)
    if not root.is_absolute():
        root = REPO_ROOT / root
    rc = cfg.research
    model_half = rc.costs["NIFTY"].half_spread_points
    slip = rc.slippage_ticks_per_side * rc.option_tick

    days = sorted({d for d, _k, _p in stored_days(root)})
    if a.days > 0:
        days = days[-a.days :]
    found = [s for s in (day_samples(root, d) for d in days) if s and s["rows"]]
    if not found:
        print(f"No archived days with NIFTY option quotes under {root}.")
        return 2

    print("NIFTY at-the-money option spread, every minute 09:30-15:00 (half of ask - bid, Rs)")
    print(
        f"{'day':<11} {'trading':<11} {'minutes':>8} {'median':>7} {'p75':>6} {'p90':>6}  lot@ask"
    )
    per_day = []
    for s in found:
        hs = [r[1] for r in s["rows"]]
        sm = summary(hs, [r[2] for r in s["rows"]])
        coverage = len({r[0] for r in s["rows"]})
        tag = "next week" if s["expiry_day"] else f"{s['expiry']:%d %b}"
        print(
            f"{s['day'].isoformat():<11} {tag:<11} {coverage:>4}/{s['minutes']:<3} "
            f"{sm['half_spread_median']:>7.2f} {sm['half_spread_p75']:>6.2f} "
            f"{sm['half_spread_p90']:>6.2f}  {sm['lot_at_best_ask_pct']:>5.1f}%"
            + ("  (raw ticks only)" if s["kind"] == "raw" else "")
        )
        per_day.append(
            {
                "day": s["day"].isoformat(),
                "expiry": s["expiry"].isoformat(),
                "kind": s["kind"],
                "minutes_covered": coverage,
                **sm,
            }
        )

    rows = [r for s in found for r in s["rows"]]
    hs_all = [r[1] for r in rows]
    overall = summary(hs_all, [r[2] for r in rows])
    by_time = {}
    print("\nBy time of day (all days):")
    for name, lo, hi in BUCKETS:
        sel = [r for r in rows if lo <= r[0] < hi]
        if sel:
            by_time[name] = summary([r[1] for r in sel], [r[2] for r in sel])
            b = by_time[name]
            print(
                f"  {name}  median {b['half_spread_median']:.2f}  p75 {b['half_spread_p75']:.2f}"
                f"  p90 {b['half_spread_p90']:.2f}  ({b['samples']} quotes)"
            )
    suggest = overall["half_spread_p75"]
    print(
        f"\nAll {len(found)} day(s): median {overall['half_spread_median']:.2f}, "
        f"p75 {overall['half_spread_p75']:.2f}, p90 {overall['half_spread_p90']:.2f}; "
        f"a whole lot at the best ask {overall['lot_at_best_ask_pct']:.0f}% of the time."
    )
    print(
        f"Studies assume half-spread {model_half:.2f}: spread + slippage "
        f"Rs {round_trip(model_half, slip):.0f}/lot round trip. "
        f"Measured (p75, to stay careful): Rs {round_trip(suggest, slip):.0f}."
    )
    print(f"On the laptop: python -m app.tools.mine --score --half-spread {suggest:.2f} --luck 20")
    out = REPO_ROOT / "reports" / "spread"
    out.mkdir(parents=True, exist_ok=True)
    f = out / f"spread_{found[0]['day']}_{found[-1]['day']}.json"
    report = {
        "model_half_spread": model_half,
        "slippage_per_side": slip,
        "overall": overall,
        "suggested_half_spread": suggest,
        "by_time": by_time,
        "days": per_day,
    }
    f.write_text(json.dumps(report, indent=1), encoding="utf-8")
    print(f"Written: {f.relative_to(REPO_ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
