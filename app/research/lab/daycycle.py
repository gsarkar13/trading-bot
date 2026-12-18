"""Day-cycle study (D152): every Lab strategy on Day1-Day10 of a contract's last two weeks,
calls and puts apart, with weekly / monthly / yearly consistency.

Each strategy runs once on the index (its signals do not depend on the contract); every
trade is then priced twice from REAL option candles only:

  * the NEAREST weekly contract (Day6-Day10; Day10 = its expiry day, traded on its last
    day: the 5-year history holds it every day)
  * the NEXT weekly contract (Day1-Day5; from `options_next.db`, `day0_import --next-week`,
    or the Day0 store on expiry days). A day without next week's real candles is not
    tested; the report counts them.

Day numbers count back from the contract's expiry in trading days: Day10 = the expiry
day, Day9 = the trading day before, ... Day1 = nine trading days before. A holiday week
simply has no Day6 (or Day1). "Monthly" = the last expiry of its month.

Choosing days without hindsight: for each strategy, a (day, side) cell is KEPT when the
older period (before `unseen_from`) has >= MIN_CELL_TRADES trades, positive ₹/trade and
profit factor >= MIN_CELL_PF. The kept cells are the strategy's "day plan"; the plan is
then judged on the unseen period only. When one signal falls in two kept cells (the
next-week contract on Day k and the nearest one on Day k+5 are the same calendar day),
the cell with the better older-period ₹/trade is traded, so a signal is one trade.
"""

from __future__ import annotations

import bisect
import datetime as dt
import statistics
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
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
from app.research.stats import max_drawdown

M = dt.timedelta(minutes=1)
MIN_CELL_TRADES = 10
MIN_CELL_PF = 1.1
MIN_PLAN_TRADES = 15  # unseen trades a plan needs before it gets a verdict
NEAR, NEXT = "near", "next"
LABEL = {NEAR: "this week", NEXT: "next week"}


@dataclass(frozen=True)
class Priced:
    """One trade on one contract."""

    sid: str
    at: dt.datetime
    day: int  # 1..10
    side: str  # "CE" / "PE"
    contract: str  # NEAR / NEXT
    expiry: dt.date
    monthly: bool
    net: float  # 1 lot, after charges and spread
    oos: bool
    signal: int  # index of the trade in its strategy's list (one signal, two contracts)


@dataclass
class Cell:
    n: int = 0
    wins: int = 0
    net: float = 0.0
    gross_win: float = 0.0
    gross_loss: float = 0.0

    def add(self, x: float) -> None:
        self.n += 1
        self.net += x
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
    def pf_or_inf(self) -> float:
        """Profit factor, infinite when nothing lost (for comparisons)."""
        if self.gross_loss > 0:
            return self.gross_win / self.gross_loss
        return float("inf") if self.gross_win > 0 else 0.0

    @property
    def win(self) -> float | None:
        return round(self.wins / self.n, 3) if self.n else None

    def row(self, p: str) -> dict[str, Any]:
        return {
            f"{p} trades": self.n,
            f"{p} win %": None if self.win is None else round(self.win * 100, 1),
            f"{p} ₹/trade": self.exp,
            f"{p} PF": self.pf,
            f"{p} net ₹": round(self.net, 2),
        }


@dataclass
class Plan:
    sid: str
    name: str
    cells: list[tuple[int, str, str]] = field(default_factory=list)  # kept (day, contract, side)
    trades: list[Priced] = field(default_factory=list)
    oos: Cell = field(default_factory=Cell)
    older: Cell = field(default_factory=Cell)
    verdict: str = ""
    why: list[str] = field(default_factory=list)
    consistency: dict[str, Any] = field(default_factory=dict)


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
    """(nearest expiry on or after d, the one after it)."""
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


def real_leg(pricer: Pricer, t: Trade, exp: dt.date, store: Any, strike_step: int) -> float | None:
    """1-lot net ₹ of the trade on `exp` from real candles in `store`, else None."""
    if store is None or t.exit_at is None or t.exit is None:
        return None
    call = t.direction == "LONG_CE"
    ot = "CE" if call else "PE"
    strike = round(t.entry / strike_step) * strike_step  # at the money (config: ATM)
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


def price_both(
    sid: str,
    trades: Sequence[Trade],
    pricer: Pricer,
    near_store: Any,
    next_stores: Sequence[Any],
    expiries: Sequence[dt.date],
    monthly: set[dt.date],
    counter: DayCounter,
    oos_from: dt.date,
    missing: dict[str, int],
) -> list[Priced]:
    out: list[Priced] = []
    step = int(pricer.specs["NIFTY"].strike_interval)
    for i, t in enumerate(trades):
        d = to_ist(t.entry_at).date()
        pair = contracts_for(d, expiries)
        if pair is None:
            continue
        side = "CE" if t.direction == "LONG_CE" else "PE"
        for kind, exp in zip((NEAR, NEXT), pair, strict=True):
            day = 10 - counter.between(d, exp)
            if not 1 <= day <= 10:
                missing["day_outside_1_10"] += 1
                continue
            stores = [near_store] if kind == NEAR else list(next_stores)
            net = None
            for st in stores:
                net = real_leg(pricer, t, exp, st, step)
                if net is not None:
                    break
            if net is None:
                missing[f"{kind}_no_real_prices"] += 1
                continue
            out.append(
                Priced(sid, t.entry_at, day, side, kind, exp, exp in monthly, net, d >= oos_from, i)
            )
    return out


def weekly_monthly_yearly(trades: Sequence[Priced]) -> dict[str, Any]:
    """Share of profitable weeks / months / years and the worst of each."""
    out: dict[str, Any] = {}
    for name, key in (
        ("week", lambda d: f"{d.isocalendar()[0]}-W{d.isocalendar()[1]:02d}"),
        ("month", lambda d: d.strftime("%Y-%m")),
        ("year", lambda d: str(d.year)),
    ):
        pnl: dict[str, float] = defaultdict(float)
        for t in trades:
            pnl[key(to_ist(t.at).date())] += t.net
        vals = list(pnl.values())
        out[f"{name}s_traded"] = len(vals)
        out[f"{name}s_profitable"] = sum(1 for v in vals if v > 0)
        out[f"worst_{name}"] = round(min(vals), 2) if vals else None
        out[f"best_{name}"] = round(max(vals), 2) if vals else None
        if name == "year":
            out["per_year"] = {k: round(v, 2) for k, v in sorted(pnl.items())}
    out["max_drawdown"] = round(
        max_drawdown([t.net for t in sorted(trades, key=lambda x: x.at)]), 2
    )
    return out


def make_plan(sid: str, name: str, priced: Sequence[Priced]) -> Plan:
    # keyed by the contract too: a holiday-shortened week can make next week's contract
    # Day6 (Codex on PR #106), which must not mix with the nearest contract's Day6
    cells: dict[tuple[int, str, str], Cell] = defaultdict(Cell)
    for p in priced:
        if not p.oos:
            cells[(p.day, p.contract, p.side)].add(p.net)
    kept = {
        k: c
        for k, c in cells.items()
        if c.n >= MIN_CELL_TRADES and (c.exp or 0) > 0 and c.pf_or_inf >= MIN_CELL_PF
    }
    plan = Plan(sid, name, sorted(kept))
    best: dict[int, Priced] = {}  # one trade per signal: the better older-period cell
    for p in priced:
        c = kept.get((p.day, p.contract, p.side))
        if c is None:
            continue
        cur = best.get(p.signal)
        if cur is None or (c.exp or 0) > (kept[(cur.day, cur.contract, cur.side)].exp or 0):
            best[p.signal] = p
    plan.trades = sorted(best.values(), key=lambda p: p.at)
    for p in plan.trades:
        (plan.oos if p.oos else plan.older).add(p.net)
    judge(plan)
    return plan


def judge(p: Plan) -> None:
    o = p.oos
    unseen = [t for t in p.trades if t.oos]
    p.consistency = weekly_monthly_yearly(unseen) if unseen else {}
    if not p.cells:
        p.verdict, p.why = "No day plan", ["no (day, side) cell was profitable on older data"]
        return
    if o.n < MIN_PLAN_TRADES:
        p.verdict = "Not enough trades"
        p.why = [f"only {o.n} unseen trades on its chosen days (need {MIN_PLAN_TRADES}+)"]
        return
    exp, pf = o.exp or 0.0, o.pf_or_inf
    c = p.consistency
    months = f"{c.get('months_profitable', 0)}/{c.get('months_traded', 0)} months profitable"
    if exp > 0 and pf >= 1.2:
        p.verdict = "Candidate"
        p.why = [f"chosen days hold up unseen: +₹{exp:.0f}/trade, PF {o.pf or 'no losses'}", months]
    elif exp > 0:
        p.verdict = "Marginal"
        p.why = [f"small unseen edge (PF {o.pf})", months]
    else:
        p.verdict = "Collapsed"
        p.why = ["days chosen on older data lost money unseen", months]


@dataclass
class Result:
    plans: list[Plan]
    cells: list[dict[str, Any]]  # strategy x day x side, older and unseen
    days: list[dict[str, Any]]  # all strategies pooled: day x side x weekly/monthly
    meta: dict[str, Any]


def run(
    engine: Engine,
    cfg: PlatformConfig,
    defs: Sequence[StrategyDef],
    a: dt.date,
    b: dt.date,
    unseen_from: dt.date,
    half_spread: float | None = None,
    progress: Callable[[int, int, str], None] = lambda i, n, s: None,
) -> Result:
    from app.research import day0_options as d0

    hist = history_inputs(cfg)
    if hist.dhan is None:
        raise ValueError("the trusted 5-year option history is needed (dhan_check)")
    nxt = d0.open_next()
    next_stores = [s for s in (nxt, hist.day0) if s is not None]
    chain = hist.chain
    if nxt is not None and chain is not None:
        # expiry-day chains from the next-week store, which holds every day the Day0 store
        # does and more (Codex on PR #106); other days keep the 5-year history's chain
        from app.research import dhan_options as dh
        from app.research.history_chain import HistoryChains

        chain.close()
        chain = HistoryChains(dh.DB_PATH, d0.NEXT_PATH, list(hist.dhan.expiries()))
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
    # no Day0 store here: the simulation must not skip expiry days (both contracts are
    # priced afterwards, from real candles only)
    charges = ChargesTable(REPO_ROOT / "config" / "charges.yaml")
    pricer = Pricer(cfg, ds, specs, cals, charges, hist.dhan, None, half_spread)
    expiries = list(hist.dhan.expiries())
    monthly = monthly_set(expiries)
    counter = DayCounter(d.trading_days)
    missing: dict[str, int] = defaultdict(int)
    plans: list[Plan] = []
    cell_rows: list[dict[str, Any]] = []
    pooled: dict[tuple[int, str, str, bool, bool], Cell] = defaultdict(Cell)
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
            unseen_from,
            missing,
        )
        cells: dict[tuple[int, str, str], tuple[Cell, Cell, int]] = {}
        for p in priced:
            key = (p.day, p.contract, p.side)
            older, unseen, mon = cells.get(key, (Cell(), Cell(), 0))
            (unseen if p.oos else older).add(p.net)
            cells[key] = (older, unseen, mon + (1 if p.monthly else 0))
            pooled[(p.day, p.contract, p.side, p.monthly, p.oos)].add(p.net)
        for (day, contract, side), (older, unseen, mon) in sorted(cells.items()):
            cell_rows.append(
                {
                    "Strategy": sd.name,
                    "id": sd.id,
                    "Day": day,
                    "Contract": LABEL[contract],
                    "Side": side,
                    "Monthly-expiry trades": mon,
                    **older.row("Older"),
                    **unseen.row("Unseen"),
                }
            )
        plans.append(make_plan(sd.id, sd.name, priced))
    progress(len(defs), len(defs), "done")
    day_rows = []
    for day, contract, side, mon in sorted({k[:4] for k in pooled}):
        o, u = (
            pooled.get((day, contract, side, mon, False)),
            pooled.get((day, contract, side, mon, True)),
        )
        day_rows.append(
            {
                "Day": day,
                "Contract": LABEL[contract],
                "Side": side,
                "Expiry": "monthly" if mon else "weekly",
                **(o or Cell()).row("Older"),
                **(u or Cell()).row("Unseen"),
            }
        )
    order = {"Candidate": 0, "Marginal": 1, "Collapsed": 2, "Not enough trades": 3}
    plans.sort(key=lambda p: (order.get(p.verdict, 9), -(p.oos.exp or -1e9)))
    days = sorted(d.trading_days)
    in_run = [x for x in days if a <= x <= b]
    meta = {
        "from": str(in_run[0]) if in_run else str(a),
        "to": str(in_run[-1]) if in_run else str(b),
        "unseen_from": str(unseen_from),
        "half_spread": cm_half(cfg) if half_spread is None else half_spread,
        "strategies": len(defs),
        "next_week_store_days": len(d0.stored_days(d0.NEXT_PATH)) if nxt is not None else 0,
        "day0_store_days": len(d0.stored_days()) if hist.day0 is not None else 0,
        "not_priced": dict(missing),
        "rules": {
            "keep_cell": f">= {MIN_CELL_TRADES} older trades, ₹/trade > 0, PF >= {MIN_CELL_PF}",
            "plan_verdict": f">= {MIN_PLAN_TRADES} unseen trades; Candidate: ₹/trade > 0 and "
            "PF >= 1.2",
        },
    }
    if chain is not None:
        chain.close()
    return Result(plans, cell_rows, day_rows, meta)


def cell_label(day: int, contract: str, side: str) -> str:
    """ "D7 CE"; the contract is named only where it is not the usual one for that day
    (a holiday-shortened week)."""
    usual = NEXT if day <= 5 else NEAR
    return f"D{day} {side}" + ("" if contract == usual else f" ({LABEL[contract]})")


def plan_row(i: int, p: Plan) -> dict[str, Any]:
    c = p.consistency
    return {
        "Rank": i,
        "Verdict": p.verdict,
        "Strategy": p.name,
        "id": p.sid,
        "Days (side)": ", ".join(cell_label(d, c, s) for d, c, s in p.cells),
        "Why": "; ".join(p.why),
        **p.older.row("Older"),
        **p.oos.row("Unseen"),
        "Unseen weeks +": f"{c.get('weeks_profitable', 0)}/{c.get('weeks_traded', 0)}",
        "Unseen months +": f"{c.get('months_profitable', 0)}/{c.get('months_traded', 0)}",
        "Unseen years +": f"{c.get('years_profitable', 0)}/{c.get('years_traded', 0)}",
        "Worst unseen week ₹": c.get("worst_week"),
        "Worst unseen month ₹": c.get("worst_month"),
        "Unseen drawdown ₹": c.get("max_drawdown"),
    }


def write_excel(path: Any, res: Result) -> Any:
    from openpyxl import Workbook

    from app.research.lab.excel import _sheet

    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Plans"
    _sheet(ws, [plan_row(i, p) for i, p in enumerate(res.plans, 1)])
    _sheet(wb.create_sheet("Days (all strategies)"), res.days)
    _sheet(wb.create_sheet("Strategy x day"), res.cells)
    years: list[dict[str, Any]] = []
    for p in res.plans:
        older = weekly_monthly_yearly(p.trades).get("per_year", {}) if p.trades else {}
        years.append({"Strategy": p.name, "Verdict": p.verdict, **older})
    _sheet(wb.create_sheet("Plan by year"), years)
    rm = wb.create_sheet("Read me")
    for line in (__doc__ or "").strip().splitlines():
        rm.append([line])
    rm.append([])
    for k, v in res.meta.items():
        rm.append([k, str(v)])
    wb.save(path)
    return path


def summary(res: Result, top: int = 15) -> dict[str, Any]:
    def mean(xs: list[float]) -> float | None:
        return round(statistics.fmean(xs), 2) if xs else None

    return {
        "meta": res.meta,
        "verdicts": {
            v: sum(1 for p in res.plans if p.verdict == v) for v in {p.verdict for p in res.plans}
        },
        "plans": [plan_row(i, p) for i, p in enumerate(res.plans[:top], 1)],
        "days": res.days,
        "unseen_per_trade_of_candidates": mean(
            [p.oos.exp for p in res.plans if p.verdict == "Candidate" and p.oos.exp is not None]
        ),
    }
