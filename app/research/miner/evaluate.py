"""From events and their exits to strategies that held up (D126).

A setup is a key: timeframe | formation | level it happened at | one context condition
(or a day type). Every key is scored for every exit, in rupees per lot from real option
prices after charges. The history is cut in three, and a key must earn its place in
order: found in DISCOVERY, confirmed in VALIDATION, and only then looked at in TEST.

Level A (may go to paper trading): profit after charges in all three periods, profit
factor >= 1.3 overall, >= 60 trades, profitable in at least 4 of the 5 years, and a worst
drawdown no bigger than an average year's profit. Level B: Level A and >= 60% winners.
At most one trade per setup per day (the first). Setups that mostly trade the same days
as a better one are dropped as duplicates."""

from __future__ import annotations

import datetime as dt
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from app.research.miner import exits as _exits
from app.research.miner.data import MinerData, day_type
from app.research.miner.events import Event

# The exits being scored: the trailing/fixed set (exits.VARIANTS) unless a study brings
# its own (the scalping study, D159). Changed in place so every reader sees the same list.
VARIANTS: list[str] = list(_exits.VARIANTS)


def use_variants(names: list[str]) -> None:
    VARIANTS[:] = names


DISCOVERY_END = dt.date(2024, 6, 30)
VALIDATION_END = dt.date(2025, 6, 30)
MIN_DISCOVERY = 40
MIN_VALIDATION = 12
MIN_TEST = 8
MIN_TOTAL = 60
PF_DISCOVERY = 1.2
PF_ALL = 1.3
WIN_B = 0.60
MAX_OVERLAP = 0.6


def split_of(
    d: dt.date, disc_end: dt.date = DISCOVERY_END, val_end: dt.date = VALIDATION_END
) -> int:
    return 0 if d <= disc_end else 1 if d <= val_end else 2


def year_bucket(d: dt.date) -> str:
    return "2021-22" if d.year <= 2022 else str(d.year)


def keys_of(e: Event) -> list[str]:
    base = f"{e.tf}m|{e.pattern}"
    out = [f"{base}|*|*", f"{base}|*|{day_type(e.dte)}"]
    out += [f"{base}|*|{c}" for c in e.context]
    for loc in e.locations:
        out.append(f"{base}|{loc}|*")
        out.append(f"{base}|{loc}|{day_type(e.dte)}")
        out += [f"{base}|{loc}|{c}" for c in e.context]
    return out


@dataclass
class Stats:
    n: int = 0
    net: float = 0.0
    wins: int = 0
    gross_win: float = 0.0
    gross_loss: float = 0.0
    ss: float = 0.0  # sum of squares, for the t-statistic

    def add(self, x: float) -> None:
        self.n += 1
        self.net += x
        self.ss += x * x
        if x > 0:
            self.wins += 1
            self.gross_win += x
        else:
            self.gross_loss -= x

    @property
    def exp(self) -> float:
        return self.net / self.n if self.n else 0.0

    @property
    def t(self) -> float:
        """How many standard errors the average trade is above zero (about 2 = could be
        luck once in 40 tries; with hundreds of thousands of tries, far more is needed)."""
        if self.n < 2:
            return 0.0
        var = (self.ss - self.net * self.net / self.n) / (self.n - 1)
        return self.exp / (var / self.n) ** 0.5 if var > 0 else 0.0

    @property
    def pf(self) -> float:
        return (
            self.gross_win / self.gross_loss
            if self.gross_loss > 0
            else (99.0 if self.gross_win else 0.0)
        )

    @property
    def win(self) -> float:
        return self.wins / self.n if self.n else 0.0

    @property
    def payoff(self) -> float:
        lw = self.n - self.wins
        if not self.wins or not lw:
            return 0.0
        return (self.gross_win / self.wins) / (self.gross_loss / lw)

    def row(self) -> dict[str, Any]:
        return {
            "trades": self.n,
            "net": round(self.net),
            "per_trade": round(self.exp, 1),
            "win_rate": round(self.win, 3),
            "profit_factor": round(self.pf, 2),
            "avg_win_to_loss": round(self.payoff, 2),
            "t_stat": round(self.t, 2),
        }


@dataclass
class Result:
    """One event's outcome for every exit: (rupees per lot or None, R)."""

    event: Event
    by_variant: list[tuple[float | None, float]]
    exit_idx: list[int] = field(default_factory=list)  # last exit minute per variant


@dataclass
class Survivor:
    key: str
    variant: str
    lots: int
    level: str
    score: float
    all: Stats
    periods: list[Stats]
    years: dict[str, Stats]
    day_types: dict[str, Stats]
    max_drawdown: float
    avg_r: float
    best_r: float
    event_ids: list[int] = field(default_factory=list)

    def row(self) -> dict[str, Any]:
        tf, pattern, loc, ctx = self.key.split("|")
        allowed = [k for k, s in sorted(self.day_types.items()) if s.n >= 8 and s.exp > 0]
        return {
            "level": self.level,
            "timeframe": tf,
            "formation": pattern,
            "at_level": loc,
            "condition": ctx,
            "exit": self.variant,
            "lots": self.lots,
            **{f"all_{k}": v for k, v in self.all.row().items()},
            "discovery_per_trade": round(self.periods[0].exp, 1),
            "validation_per_trade": round(self.periods[1].exp, 1),
            "test_per_trade": round(self.periods[2].exp, 1),
            "test_trades": self.periods[2].n,
            "years_profitable": sum(1 for s in self.years.values() if s.net > 0),
            "max_drawdown": round(self.max_drawdown),
            "avg_R": round(self.avg_r, 2),
            "best_R": round(self.best_r, 1),
            "good_day_types": ", ".join(allowed),
        }


def evaluate(
    data: MinerData,
    results: list[Result],
    *,
    disc_end: dt.date = DISCOVERY_END,
    val_end: dt.date = VALIDATION_END,
    max_out: int = 50,
    light: bool = False,
    min_t: float = 0.0,
) -> dict[str, Any]:
    """Score every key x exit; return survivors, exit comparison and the search size
    (`light`: only the counts, for the luck check)."""
    members: dict[str, list[int]] = defaultdict(list)  # key -> result indices
    last_day: dict[str, int] = {}  # results come in time order: first event per day wins
    for ri, res in enumerate(results):
        day = res.event.day
        for k in keys_of(res.event):
            if last_day.get(k) == day:
                continue  # one trade per setup per day
            last_day[k] = day
            members[k].append(ri)
    days = data.days
    tested = 0
    cands: list[Survivor] = []
    nv = len(VARIANTS)
    for key, idxs in members.items():
        if len(idxs) < MIN_DISCOVERY:
            continue
        for vi in range(nv):
            VARIANTS[vi]
            periods = [Stats(), Stats(), Stats()]
            for ri in idxs:
                rs, _ = results[ri].by_variant[vi]
                if rs is not None:
                    periods[split_of(days[results[ri].event.day], disc_end, val_end)].add(rs)
            if periods[0].n < MIN_DISCOVERY:
                continue
            tested += 1
            p0, p1, _p2 = periods
            if not (p0.exp > 0 and p0.pf >= PF_DISCOVERY and p1.n >= MIN_VALIDATION and p1.exp > 0):
                continue
            cands.append(_survivor(key, vi, idxs, results, data, periods))
    passed = [c for c in cands if c.level in ("A", "B")]
    t_values = [c.all.t for c in passed]
    if light:
        return {
            "tested": tested,
            "confirmed_in_validation": len(cands),
            "level_a_or_b": len(passed),
            "t_values": t_values,
        }
    passed = [c for c in passed if c.all.t >= min_t]
    passed.sort(key=lambda s: -s.score)
    kept: list[Survivor] = []
    for lots in (1, 2):
        mine: list[Survivor] = []
        for s in (x for x in passed if x.lots == lots):
            if any(x.key == s.key for x in mine):
                continue  # best exit per setup only
            ds = {results[i].event.day for i in s.event_ids}
            if any(
                _jaccard(ds, {results[i].event.day for i in x.event_ids}) > MAX_OVERLAP
                for x in mine
            ):
                continue
            mine.append(s)
            if len(mine) >= max_out:
                break
        kept += mine
    return {
        "tested": tested,
        "confirmed_in_validation": len(cands),
        "level_a_or_b": len(t_values),
        "t_values": t_values,
        "survivors": kept,
        "exits": exit_comparison(results, data, disc_end, val_end),
        "patterns": pattern_table(results, data),
    }


def _survivor(
    key: str,
    vi: int,
    idxs: list[int],
    results: list[Result],
    data: MinerData,
    periods: list[Stats],
) -> Survivor:
    days = data.days
    years: dict[str, Stats] = defaultdict(Stats)
    dts: dict[str, Stats] = defaultdict(Stats)
    total = Stats()
    eq = peak = dd = 0.0
    rs_r: list[float] = []
    ids: list[int] = []
    for ri in idxs:
        e = results[ri].event
        rs, r = results[ri].by_variant[vi]
        if rs is None:
            continue
        total.add(rs)
        years[year_bucket(days[e.day])].add(rs)
        dts[day_type(e.dte)].add(rs)
        eq += rs
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
        rs_r.append(r)
        ids.append(ri)
    variant = VARIANTS[vi]
    lots = 2 if "+half" in variant else 1
    # the years the history spans, not only those the setup traded in: a setup idle for
    # whole years must not pass "4 of 5 years" with 3 of 3
    span = {year_bucket(d) for d in days}
    n_years = max(1, len(span))
    yearly_avg = total.net / n_years
    good_years = sum(1 for s in years.values() if s.n >= 5 and s.net > 0)
    level = "-"
    if (
        total.n >= MIN_TOTAL
        and total.pf >= PF_ALL
        and all(p.exp > 0 for p in periods)
        and periods[2].n >= MIN_TEST
        and good_years >= min(4, len(span))
        and dd <= max(yearly_avg, 0.0)
    ):
        level = "B" if total.win >= WIN_B else "A"
    score = periods[1].exp + periods[2].exp  # judged on what discovery never saw
    return Survivor(
        key,
        variant,
        lots,
        level,
        score,
        total,
        periods,
        dict(years),
        dict(dts),
        dd,
        sum(rs_r) / len(rs_r) if rs_r else 0.0,
        max(rs_r) if rs_r else 0.0,
        ids,
    )


def _jaccard(a: set[int], b: set[int]) -> float:
    return len(a & b) / len(a | b) if a and b else 0.0


def exit_comparison(
    results: list[Result], data: MinerData, disc_end: dt.date, val_end: dt.date
) -> list[dict[str, Any]]:
    """Every exit over every event: does trailing beat a fixed target at all?"""
    out = []
    for vi, v in enumerate(VARIANTS):
        s, rsum, n, big = Stats(), 0.0, 0, 0
        for res in results:
            rs, r = res.by_variant[vi]
            rsum += r
            n += 1
            big += r >= 5
            if rs is not None:
                s.add(rs)
        out.append(
            {"exit": v, **s.row(), "avg_R": round(rsum / n, 3) if n else 0.0, "trades_5R_plus": big}
        )
    return out


def pattern_table(results: list[Result], data: MinerData) -> list[dict[str, Any]]:
    """Each formation x timeframe, with its best exit over the whole history."""
    by: dict[str, list[Result]] = defaultdict(list)
    for res in results:
        by[f"{res.event.tf}m|{res.event.pattern}"].append(res)
    out = []
    for k, rs in sorted(by.items()):
        best: tuple[float, str, Stats] | None = None
        for vi, v in enumerate(VARIANTS):
            s = Stats()
            for res in rs:
                x = res.by_variant[vi][0]
                if x is not None:
                    s.add(x)
            if s.n and (best is None or s.exp > best[0]):
                best = (s.exp, v, s)
        if best:
            tf, p = k.split("|")
            out.append(
                {
                    "timeframe": tf,
                    "formation": p,
                    "occurrences": len(rs),
                    "best_exit": best[1],
                    **best[2].row(),
                }
            )
    return out


def shuffled(
    results: list[Result], data: MinerData, seed: int, disc_end: dt.date, val_end: dt.date
) -> list[Result]:
    """The luck check's input. Whole days are swapped: every event of a day takes the
    outcomes of the events of another random day (same timeframe, direction and period),
    so trend days stay trend days and same-day trades stay alike, but a setup's labels no
    longer point at its own trades. Whatever passes on this passed by chance."""
    import random

    rng = random.Random(seed)  # noqa: S311 - research shuffle, not security
    groups: dict[tuple[int, int, int], dict[int, list[int]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for i, r in enumerate(results):
        e = r.event
        g = (e.tf, e.direction, split_of(data.days[e.day], disc_end, val_end))
        groups[g][e.day].append(i)
    out: list[Result] = list(results)
    for by_day in groups.values():
        # days in random order, each day's trades kept together (in random order), laid
        # end to end and handed out to the events in their own order: every outcome is
        # used exactly once, and most events get outcomes from one donor day
        donors = list(by_day)
        rng.shuffle(donors)
        stream: list[int] = []
        for dd in donors:
            src = by_day[dd][:]
            rng.shuffle(src)
            stream += src
        targets = [a for d in by_day for a in by_day[d]]
        for a, b in zip(targets, stream, strict=True):
            out[a] = Result(results[a].event, results[b].by_variant, results[b].exit_idx)
    return out


def luck_check(
    data: MinerData,
    results: list[Result],
    runs: int,
    disc_end: dt.date = DISCOVERY_END,
    val_end: dt.date = VALIDATION_END,
) -> list[list[float]]:
    """t-statistics of the Level A/B setups found on shuffled outcomes, one list per run."""
    return [
        evaluate(
            data,
            shuffled(results, data, seed, disc_end, val_end),
            disc_end=disc_end,
            val_end=val_end,
            light=True,
        )["t_values"]
        for seed in range(runs)
    ]


THRESHOLDS = (0.0, 2.0, 2.5, 3.0, 3.5, 4.0, 5.0)


def strictness(
    real: list[float], luck: list[list[float]]
) -> tuple[list[dict[str, Any]], float | None]:
    """Real vs luck counts at rising t-statistic bars, and the lowest bar at which the real
    search clearly beats chance (>= 5 setups, >= 3x the luck average and above every luck
    run), or None when no bar does."""
    rows, chosen = [], None
    for th in THRESHOLDS:
        r = sum(1 for t in real if t >= th)
        lk = [sum(1 for t in run if t >= th) for run in luck]
        avg = sum(lk) / len(lk) if lk else 0.0
        ok = r >= 5 and r >= 3 * avg and (not lk or r > max(lk))
        rows.append(
            {"min_t": th, "real": r, "luck": lk, "luck_avg": round(avg, 1), "beats_luck": ok}
        )
        if ok and chosen is None:
            chosen = th
    return rows, chosen


def portfolio(survivors: list[Survivor], results: list[Result], data: MinerData) -> dict[str, Any]:
    """All the given setups traded together (each its own trades, 1 position per setup):
    rupees per day, drawdown, and how many positions were open at once."""
    if not survivors:
        return {}
    by_day: dict[int, float] = defaultdict(float)
    spans: list[tuple[int, int]] = []
    n = 0
    for s in survivors:
        vi = VARIANTS.index(s.variant)
        mult = s.lots  # rupees are per lot: a 2-lot setup trades 2 lots
        for ri in s.event_ids:
            rs = results[ri].by_variant[vi][0]
            if rs is None:
                continue
            e = results[ri].event
            by_day[e.day] += rs * mult
            n += 1
            ex = results[ri].exit_idx[vi] if results[ri].exit_idx else e.entry_idx
            spans.append((e.entry_idx, ex))
    eq = peak = dd = 0.0
    yearly: dict[str, float] = defaultdict(float)
    weekly: dict[tuple[int, int], float] = defaultdict(float)
    monthly: dict[tuple[int, int], float] = defaultdict(float)
    for di in sorted(by_day):
        eq += by_day[di]
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
        d = data.days[di]
        yearly[year_bucket(d)] += by_day[di]
        weekly[d.isocalendar()[:2]] += by_day[di]
        monthly[(d.year, d.month)] += by_day[di]
    # entries before exits in the same minute: a trade in and out within one minute, or one
    # leaving as another arrives, was still open in that minute
    pts = sorted(
        [(a, 1) for a, _ in spans] + [(b, -1) for _, b in spans], key=lambda x: (x[0], -x[1])
    )
    cur = most = 0
    for _, k in pts:
        cur += k
        most = max(most, cur)
    vals = list(by_day.values())
    return {
        "setups": len(survivors),
        "trades": n,
        "days_traded": len(vals),
        "winning_days": sum(1 for v in vals if v > 0),
        "losing_days": sum(1 for v in vals if v <= 0),
        "net": round(sum(vals)),
        "per_year": {k: round(v) for k, v in sorted(yearly.items())},
        "best_day": round(max(vals)),
        "worst_day": round(min(vals)),
        "max_drawdown": round(dd),
        "max_open_at_once": most,
        "weeks_profitable": f"{sum(1 for v in weekly.values() if v > 0)} of {len(weekly)}",
        "worst_week": round(min(weekly.values())),
        "months_profitable": f"{sum(1 for v in monthly.values() if v > 0)} of {len(monthly)}",
        "worst_month": round(min(monthly.values())),
    }
