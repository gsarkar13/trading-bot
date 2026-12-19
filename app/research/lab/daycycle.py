"""Weekday study (D152, rewritten in D153): every Lab strategy, active on every day, each
trade priced on the CURRENT week's contract and on the NEXT week's, call and put trades
apart, by weekday.

Example: on a day of the week whose expiry is Tue 16 Dec 2026, the current week's
contract is 16 Dec and the next week's is 23 Dec. On 16 Dec itself (expiry day) the
current week's contract is the expiring 16 Dec one.

How it is done, so the numbers can be trusted:
  * each strategy runs once on the index, with the Lab's own backtester and rules (time
    guards, one trade per direction a day, costs): its signals do not depend on the
    contract
  * every trade is then priced twice, at the money, from REAL 1-minute option candles:
    current week from the 5-year history, next week from `options_next.db`
    (`day0_import --next-week`), `options_next_live.db` (recorded by the server after
    each close, D154) or the Day0 store. No formula: a trade without real
    candles for a contract is left out of that contract's numbers (the "Coverage" sheet
    shows how many)
  * the "Check" sheet re-prices the current-week trades the Lab itself priced and
    counts any difference (it must be 0)

The weekly expiry moved from Thursday to Tuesday on 1 Sep 2025, so a weekday means
something else before and after: every number is given for all years, for the
Thursday-expiry years and for the Tuesday-expiry period, with the trading days left to
the contract's expiry. All figures are 1 lot, after spread, slippage and charges.
"""

from __future__ import annotations

import bisect
import datetime as dt
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy import Engine

from app.config.loader import REPO_ROOT
from app.config.schema import Ema200HammerParams, PlatformConfig
from app.core.timeutil import to_ist
from app.research.backtest import BookSpec, Pricer, Trade, build_views, simulate
from app.research.contracts import ExpiryCalendar, load_specs
from app.research.costs import ChargesTable
from app.research.dataset import load_dataset
from app.research.lab.catalog import StrategyDef
from app.research.lab.runner import WARMUP_DAYS, cm_half, history_inputs

M = dt.timedelta(minutes=1)
CUR, NXT = "current", "next"
LABEL = {CUR: "current week", NXT: "next week"}
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri")
TUESDAY_FROM = dt.date(2025, 9, 1)  # NSE: NIFTY weekly expiry Thursday -> Tuesday
ERAS = ("thu", "tue")
ERA_NAME = {"thu": "Thu-expiry years", "tue": "Tue-expiry (Sep 2025-)"}


@dataclass(frozen=True)
class Priced:
    """One trade on one contract."""

    sid: str
    at: dt.datetime
    side: str  # "CE" (call trade) / "PE" (put trade)
    contract: str  # CUR / NXT
    expiry: dt.date
    monthly: bool
    net: float  # 1 lot, after spread, slippage and charges
    weekday: int  # 0 = Monday
    dte: int  # trading days left to the contract's expiry (0 = expiry day)
    signal: int = -1  # the trade's index in its strategy (one signal, two contracts)

    @property
    def era(self) -> str:
        return "tue" if to_ist(self.at).date() >= TUESDAY_FROM else "thu"


@dataclass
class Cell:
    n: int = 0
    wins: int = 0
    net: float = 0.0
    gross_win: float = 0.0
    gross_loss: float = 0.0
    dte_sum: int = 0
    expiry_day: int = 0

    def add(self, x: float, dte: int = 0) -> None:
        self.n += 1
        self.net += x
        self.dte_sum += dte
        self.expiry_day += 1 if dte == 0 else 0
        if x > 0:
            self.wins += 1
            self.gross_win += x
        else:
            self.gross_loss -= x

    @property
    def exp(self) -> float | None:
        return round(self.net / self.n, 2) if self.n else None

    @property
    def pf(self) -> float | None:
        return round(self.gross_win / self.gross_loss, 2) if self.gross_loss > 0 else None

    @property
    def win(self) -> float | None:
        return round(100 * self.wins / self.n, 1) if self.n else None

    def row(self, p: str) -> dict[str, Any]:
        return {
            f"{p} trades": self.n,
            f"{p} win %": self.win,
            f"{p} ₹/trade": self.exp,
            f"{p} PF": self.pf,
            f"{p} net ₹": round(self.net, 2),
        }


class DayCounter:
    """Trading days from a date to an expiry, from the stored trading days (weekdays
    past the data's end)."""

    def __init__(self, trading_days: Sequence[dt.date]) -> None:
        self.days = sorted(trading_days)

    def between(self, d: dt.date, exp: dt.date) -> int:
        """Trading days t with d < t <= exp."""
        last = self.days[-1] if self.days else d
        n = bisect.bisect_right(self.days, min(exp, last)) - bisect.bisect_right(self.days, d)
        x = max(d, last)
        while x < exp:  # beyond the stored days: weekdays
            x += dt.timedelta(days=1)
            if x.weekday() < 5:
                n += 1
        return n


def contracts_for(d: dt.date, expiries: Sequence[dt.date]) -> tuple[dt.date, dt.date] | None:
    """(current week's expiry: the nearest on or after d, next week's: the one after)."""
    i = bisect.bisect_left(expiries, d)
    if i + 1 >= len(expiries):
        return None
    return expiries[i], expiries[i + 1]


def monthly_set(expiries: Sequence[dt.date]) -> set[dt.date]:
    by: dict[tuple[int, int], dt.date] = {}
    for e in expiries:
        k = (e.year, e.month)
        by[k] = max(by.get(k, e), e)
    return set(by.values())


def real_leg(pricer: Pricer, t: Trade, exp: dt.date, store: Any, step: int) -> float | None:
    """1-lot net ₹ of the trade on `exp` from real candles in `store`, priced exactly as
    the Lab prices real candles (`Pricer.legs`), else None."""
    if store is None or t.exit_at is None or t.exit is None:
        return None
    call = t.direction == "LONG_CE"
    ot = "CE" if call else "PE"
    strike = round(t.entry / step) * step  # at the money (contracts.strike_mode: ATM)
    bars = store.contract(exp, strike, ot)
    if not bars or t.entry_at not in bars:
        return None
    xb = bars.get(t.exit_at) or bars.get(t.exit_at - M)
    if xb is None:
        return None
    rc = pricer.cfg.research
    cm = rc.costs["NIFTY"]
    half = cm.half_spread_points if pricer.half_spread is None else pricer.half_spread
    extra = half + rc.slippage_ticks_per_side * rc.option_tick
    d = to_ist(t.entry_at).date()
    lot, _ = pricer.specs["NIFTY"].lot_size(d)
    leg = pricer._price(
        d,
        strike,
        exp,
        ot,
        lot,
        bars[t.entry_at].open + extra,
        max(rc.option_tick, (xb.open if t.exit_at in bars else xb.close) - extra),
        None,
        stop_dist=0.0,
        risk_inr=0.0,
    )
    return float(leg.net_1lot)


@dataclass
class Check:
    """The Lab's own real-priced current-week trades re-priced here (must agree)."""

    compared: int = 0
    differ: int = 0
    examples: list[str] = field(default_factory=list)


def price_both(
    sid: str,
    trades: Sequence[Trade],
    pricer: Pricer,
    cur_store: Any,
    next_stores: Sequence[Any],
    expiries: Sequence[dt.date],
    monthly: set[dt.date],
    counter: DayCounter,
    missing: dict[str, int],
    check: Check | None = None,
) -> list[Priced]:
    out: list[Priced] = []
    step = int(pricer.specs["NIFTY"].strike_interval)
    for i, t in enumerate(trades):
        d = to_ist(t.entry_at).date()
        pair = contracts_for(d, expiries)
        if pair is None:
            missing["no_expiry_list"] = missing.get("no_expiry_list", 0) + 1
            continue
        side = "CE" if t.direction == "LONG_CE" else "PE"
        for kind, exp in zip((CUR, NXT), pair, strict=True):
            stores = [cur_store] if kind == CUR else list(next_stores)
            net = None
            for st in stores:
                net = real_leg(pricer, t, exp, st, step)
                if net is not None:
                    break
            if (
                check is not None
                and kind == CUR
                and exp != d
                and t.real is not None
                and t.real.expiry == exp
            ):
                check.compared += 1
                if net is None or abs(net - t.real.net_1lot) > 0.01:
                    check.differ += 1
                    if len(check.examples) < 10:
                        check.examples.append(f"{sid} {t.entry_at}: lab {t.real.net_1lot} vs {net}")
            key = f"{kind}_priced" if net is not None else f"{kind}_no_real_prices"
            missing[key] = missing.get(key, 0) + 1
            if net is None:
                continue
            out.append(
                Priced(
                    sid,
                    t.entry_at,
                    side,
                    kind,
                    exp,
                    exp in monthly,
                    net,
                    d.weekday(),
                    counter.between(d, exp),
                    i,
                )
            )
    return out


# ------------------------------------------------------------------ complete days (D155)
MIN_DAY_MINUTES = 370  # of 375: a full session (a few missing minutes are normal)
MIN_NEXT_MINUTES = 300  # next week's contract: the import's own bar (D152, D154)
CHECKS = (
    ("index", "NIFTY index minutes"),
    ("vix", "India VIX (previous close)"),
    ("current", "current week's options"),
    ("next", "next week's options"),
    ("futures", "NIFTY futures minutes (volume)"),
)


def store_minutes(path: Any) -> dict[dt.date, tuple[str | None, int]]:
    """day -> (contract held that day, minutes) from an option store's `days` table."""
    import sqlite3

    if path is None or not Path(path).exists():
        return {}
    with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as c:
        return {
            dt.date.fromisoformat(d): (e, int(n or 0))
            for d, e, n in c.execute("SELECT day, expiry, minutes FROM days")
        }


def day_status(
    days: Sequence[dt.date],
    index_minutes: dict[dt.date, int],
    futures_minutes: dict[dt.date, int],
    vix_ok: Callable[[dt.date], bool],
    current: dict[dt.date, tuple[str | None, int]],
    nexts: Sequence[dict[dt.date, tuple[str | None, int]]],
    expiries: Sequence[dt.date],
) -> dict[dt.date, dict[str, bool]]:
    """Per trading day, which data sources are complete."""
    out = {}
    for d in days:
        pair = contracts_for(d, expiries)
        cur = current.get(d)
        cur_ok = (
            pair is not None
            and cur is not None
            and cur[1] >= MIN_DAY_MINUTES
            and (cur[0] is None or cur[0] == pair[0].isoformat())
        )
        nxt_ok = pair is not None and any(
            (g := n.get(d)) is not None and g[1] >= MIN_NEXT_MINUTES and g[0] == pair[1].isoformat()
            for n in nexts
        )
        out[d] = {
            "index": index_minutes.get(d, 0) >= MIN_DAY_MINUTES,
            "vix": vix_ok(d),
            "current": cur_ok,
            "next": nxt_ok,
            "futures": futures_minutes.get(d, 0) >= MIN_DAY_MINUTES,
        }
    return out


def ranges(days: Sequence[dt.date], ok: set[dt.date]) -> list[tuple[dt.date, dt.date, int]]:
    """Unbroken runs of trading days that are all in `ok`: (first, last, days)."""
    out: list[tuple[dt.date, dt.date, int]] = []
    run: list[dt.date] = []
    for d in sorted(days):
        if d in ok:
            run.append(d)
        elif run:
            out.append((run[0], run[-1], len(run)))
            run = []
    if run:
        out.append((run[0], run[-1], len(run)))
    return out


def complete_only(
    priced: Sequence[Priced], status: dict[dt.date, dict[str, bool]], need: Sequence[str]
) -> list[Priced]:
    """Trades on days where every source in `need` is complete AND priced on both
    contracts, so current and next week are compared on exactly the same trades."""
    good = {d for d, st in status.items() if all(st[k] for k in need)}
    both: dict[int, set[str]] = defaultdict(set)
    for p in priced:
        both[p.signal].add(p.contract)
    return [p for p in priced if to_ist(p.at).date() in good and both[p.signal] == {CUR, NXT}]


@dataclass
class StratTable:
    """One strategy's numbers: (contract, side, weekday or -1 = all days) x era."""

    sid: str
    name: str
    bucket: str
    trades: int = 0  # index trades counted in this report (strict: the kept signals)
    all_trades: int = 0  # index trades on all days, before any filter
    cells: dict[tuple[str, str, int, str], Cell] = field(default_factory=dict)
    years: dict[tuple[str, str, int], float] = field(default_factory=dict)

    def add(self, p: Priced) -> None:
        for wd in (p.weekday, -1):
            for era in (p.era, "all"):
                k = (p.contract, p.side, wd, era)
                c = self.cells.get(k)
                if c is None:
                    c = self.cells[k] = Cell()
                c.add(p.net, p.dte)
        y = (p.contract, p.side, to_ist(p.at).year)
        self.years[y] = self.years.get(y, 0.0) + p.net

    def cell(self, contract: str, side: str, wd: int = -1, era: str = "all") -> Cell:
        return self.cells.get((contract, side, wd, era), Cell())


def build_table(
    sd: StrategyDef, n_trades: int, priced: Sequence[Priced], all_trades: int | None = None
) -> StratTable:
    tab = StratTable(
        sd.id, sd.name, sd.bucket, n_trades, n_trades if all_trades is None else all_trades
    )
    for p in priced:
        tab.add(p)
    return tab


@dataclass
class Result:
    tables: list[StratTable]
    check: Check
    coverage: list[dict[str, Any]]
    meta: dict[str, Any]
    data_ranges: list[dict[str, Any]] = field(default_factory=list)


def run(
    engine: Engine,
    cfg: PlatformConfig,
    defs: Sequence[StrategyDef],
    a: dt.date,
    b: dt.date,
    half_spread: float | None = None,
    progress: Callable[[int, int, str], None] = lambda i, n, s: None,
    complete: bool = False,
    require_futures: bool = False,
) -> Result:
    """`complete` (D155): keep only trades on days where every data source is complete
    (`require_futures` adds the futures minutes) and priced on both contracts."""
    from app.research import day0_options as d0

    hist = history_inputs(cfg)
    if hist.dhan is None:
        raise ValueError("the trusted 5-year option history is needed (dhan_check)")
    from app.research import next_week_live as nw

    nxt = d0.open_next()
    live = d0.open_next(nw.LIVE_PATH)  # recorded by the server after each close (D154)
    next_stores = [s for s in (nxt, live, hist.day0) if s is not None]
    chain = hist.chain
    if (nxt is not None or live is not None) and chain is not None:
        # expiry-day chains from the next-week stores (imported, then recorded), which hold
        # every day the Day0 store does and more (Codex on PR #106, #109); other days keep
        # the 5-year history's chain
        from app.research import dhan_options as dh
        from app.research.history_chain import HistoryChains

        chain.close()
        chain = HistoryChains(
            dh.DB_PATH, [d0.NEXT_PATH, nw.LIVE_PATH, d0.DB_PATH], list(hist.dhan.expiries())
        )
    ds = load_dataset(
        engine,
        ("NIFTY",),
        a - dt.timedelta(days=WARMUP_DAYS),
        b,
        with_options=False,
        on_expiry_day=cfg.contracts.nifty_expiry_day,
    )
    d = ds.per_underlying["NIFTY"]
    if not d.bars:
        raise ValueError("no NIFTY candles stored for this range")
    specs = load_specs(REPO_ROOT / "config" / "contracts.yaml")
    cals = {"NIFTY": ExpiryCalendar(specs["NIFTY"], d.trading_days)}
    s1 = cfg.strategy_params("ema200_hammer_rvol_oi")
    assert isinstance(s1, Ema200HammerParams)
    progress(0, len(defs), "building the minute views")
    views = {
        "NIFTY": build_views(
            d,
            cals["NIFTY"],
            s1.oi_window_min,
            s1.oi_strikes_each_side,
            cfg.freshness.max_chain_age_s,
            s1.futures_roll_days_before_expiry,
            vix_prior=ds.vix_prior_close,
            history_chain=chain,
            option_volume=hist.volume,
        )
    }
    # no Day0 store in the simulation: no day is skipped (both contracts are priced
    # afterwards, from real candles only)
    charges = ChargesTable(REPO_ROOT / "config" / "charges.yaml")
    pricer = Pricer(cfg, ds, specs, cals, charges, hist.dhan, None, half_spread)
    expiries = list(hist.dhan.expiries())
    monthly = monthly_set(expiries)
    counter = DayCounter(d.trading_days)
    run_days = sorted(x for x in d.trading_days if a <= x <= b)
    idx_min: dict[dt.date, int] = defaultdict(int)
    for bar in d.bars:
        idx_min[to_ist(bar.ts).date()] += 1
    fut_min: dict[dt.date, int] = defaultdict(int)
    for ts in d.futures:
        fut_min[to_ist(ts).date()] += 1
    status = day_status(
        run_days,
        idx_min,
        fut_min,
        lambda x: ds.vix_prior_close(x) is not None,
        store_minutes(getattr(hist.dhan, "path", None)),
        [store_minutes(getattr(s, "path", None)) for s in next_stores],
        expiries,
    )
    need = [k for k, _ in CHECKS if k != "futures" or require_futures]
    complete_days = {x for x, st in status.items() if all(st[k] for k in need)}
    missing: dict[str, int] = defaultdict(int)
    check = Check()
    tables: list[StratTable] = []
    cover: dict[tuple[int, int], list[int]] = defaultdict(lambda: [0, 0, 0])
    for k, sd in enumerate(defs):
        progress(k, len(defs), sd.name)
        [res] = simulate(cfg, ds, [BookSpec(sd.id, sd.id, sd.make)], views, pricer, a, b)
        priced = price_both(
            sd.id,
            res.trades,
            pricer,
            hist.dhan,
            next_stores,
            expiries,
            monthly,
            counter,
            missing,
            check,
        )
        if complete:
            priced = complete_only(priced, status, need)
        for t in res.trades:
            td = to_ist(t.entry_at).date()
            if complete and td not in complete_days:
                continue
            cover[(td.year, td.weekday())][0] += 1
        for p in priced:
            td = to_ist(p.at).date()
            cover[(td.year, td.weekday())][1 if p.contract == CUR else 2] += 1
        # strict mode counts only the signals kept (Codex on PR #111); all days alongside
        kept = len({p.signal for p in priced}) if complete else len(res.trades)
        tables.append(build_table(sd, kept, priced, len(res.trades)))
    progress(len(defs), len(defs), "done")
    coverage = [
        {
            "Year": y,
            "Weekday": WEEKDAYS[w] if w < 5 else str(w),
            "Index trades": v[0],
            "Priced on current week": v[1],
            "Priced on next week": v[2],
            "Next week coverage %": round(100 * v[2] / v[0], 1) if v[0] else None,
        }
        for (y, w), v in sorted(cover.items())
    ]
    days = sorted(x for x in d.trading_days if a <= x <= b)
    meta = {
        "from": str(days[0]) if days else str(a),
        "to": str(days[-1]) if days else str(b),
        "half_spread": cm_half(cfg) if half_spread is None else half_spread,
        "strategies": len(defs),
        "next_week_store_days": len(d0.stored_days(d0.NEXT_PATH)) if nxt is not None else 0,
        "next_week_recorded_days": len(d0.stored_days(nw.LIVE_PATH)) if live is not None else 0,
        "day0_store_days": len(d0.stored_days()) if hist.day0 is not None else 0,
        "priced": dict(missing),
        "check": {"compared": check.compared, "differ": check.differ},
        "tuesday_expiry_from": str(TUESDAY_FROM),
        "complete_only": complete,
        "complete_needs": need,
        "complete_days": len(complete_days),
        "trading_days": len(run_days),
    }
    if chain is not None:
        chain.close()
    data_ranges = []
    for key, label in (*CHECKS, ("all", "ALL of: " + ", ".join(need))):
        ok = complete_days if key == "all" else {x for x, st in status.items() if st[key]}
        for first, last, n in ranges(run_days, ok):
            data_ranges.append({"Data": label, "From": str(first), "To": str(last), "Days": n})
    return Result(tables, check, coverage, meta, data_ranges)


# ------------------------------------------------------------------ report
def _best(tab: StratTable, contract: str, era: str, min_n: int = 5) -> str:
    """Best weekday x side for a contract in an era (₹/trade, at least `min_n` trades)."""
    cands = [
        (c.exp or 0.0, f"{WEEKDAYS[wd]} {side}")
        for side in ("CE", "PE")
        for wd in range(5)
        if (c := tab.cell(contract, side, wd, era)).n >= min_n
    ]
    if not cands:
        return "-"
    v, name = max(cands)
    return f"{name} ₹{v:.0f}"


def summary_row(tab: StratTable) -> dict[str, Any]:
    row: dict[str, Any] = {"Strategy": tab.name, "id": tab.sid, "Group": tab.bucket}
    row["Index trades"] = tab.trades
    row["Index trades, all days"] = tab.all_trades
    for contract in (CUR, NXT):
        lab = "Cur" if contract == CUR else "Next"
        for side in ("CE", "PE"):
            c = tab.cell(contract, side)
            row[f"{lab} {side} trades"] = c.n
            row[f"{lab} {side} ₹/trade"] = c.exp
        tot = Cell()
        for side in ("CE", "PE"):
            c = tab.cell(contract, side)
            tot.n, tot.net = tot.n + c.n, tot.net + c.net
        row[f"{lab} ₹/trade"] = tot.exp
        for era in ERAS:
            row[f"{lab} best day ({era})"] = _best(tab, contract, era)
    return row


def weekday_rows(tab: StratTable) -> list[dict[str, Any]]:
    out = []
    for contract in (CUR, NXT):
        for side in ("CE", "PE"):
            for wd in [*range(5), -1]:
                c = tab.cell(contract, side, wd)
                if c.n == 0:
                    continue
                out.append(
                    {
                        "Strategy": tab.name,
                        "id": tab.sid,
                        "Contract": LABEL[contract],
                        "Side": side,
                        "Weekday": WEEKDAYS[wd] if wd >= 0 else "All days",
                        "Avg days to expiry": round(c.dte_sum / c.n, 1),
                        "Expiry-day trades": c.expiry_day,
                        **c.row("All"),
                        **tab.cell(contract, side, wd, "thu").row("Thu-era"),
                        **tab.cell(contract, side, wd, "tue").row("Tue-era"),
                    }
                )
    return out


def year_rows(tab: StratTable) -> list[dict[str, Any]]:
    years = sorted({y for _, _, y in tab.years})
    out = []
    for contract in (CUR, NXT):
        for side in ("CE", "PE"):
            vals = {str(y): round(tab.years.get((contract, side, y), 0.0), 2) for y in years}
            if any(vals.values()):
                out.append(
                    {"Strategy": tab.name, "Contract": LABEL[contract], "Side": side, **vals}
                )
    return out


def write_excel(path: Any, res: Result) -> Any:
    from openpyxl import Workbook

    from app.research.lab.excel import _sheet

    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Summary"
    _sheet(ws, [summary_row(t) for t in res.tables])
    _sheet(wb.create_sheet("By weekday"), [r for t in res.tables for r in weekday_rows(t)])
    _sheet(wb.create_sheet("By year"), [r for t in res.tables for r in year_rows(t)])
    _sheet(wb.create_sheet("Coverage"), res.coverage)
    _sheet(wb.create_sheet("Complete data"), res.data_ranges)
    chk = wb.create_sheet("Check")
    chk.append(["Lab trades re-priced (current week, non-expiry days)", res.check.compared])
    chk.append(["Different from the Lab", res.check.differ])
    for e in res.check.examples:
        chk.append([e])
    rm = wb.create_sheet("Read me")
    for line in (__doc__ or "").strip().splitlines():
        rm.append([line])
    rm.append([])
    for k, v in res.meta.items():
        rm.append([k, str(v)])
    wb.save(path)
    return path


def summary(res: Result) -> dict[str, Any]:
    return {
        "meta": res.meta,
        "check_examples": res.check.examples,
        "strategies": [summary_row(t) for t in res.tables],
        # the same detail as the workbook (Codex on PR #108): weekday x contract x side
        # with the Thursday- and Tuesday-expiry periods, and the yearly results
        "by_weekday": [r for t in res.tables for r in weekday_rows(t)],
        "by_year": [r for t in res.tables for r in year_rows(t)],
        "coverage": res.coverage,
        "data_ranges": res.data_ranges,
    }
