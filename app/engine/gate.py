"""Phase 3 gate per strategy (brief section 21). Real money stays off for a strategy
until its report passes. Thresholds come from config `gate` (the trader may edit them).

Evaluated on the strategy's SHADOW book (proposal P1, D53): every one of its own
signals, after charges, independent of shared slots. The comparison with the PDH/PDL
baseline uses the baseline's shadow book over the same dates.

"Zero invariant violations" and "zero reconciliation mismatches" are counted across
the whole platform over the period (stricter than per strategy: a broken invariant
anywhere is a reason not to trust any strategy with real money yet).

An override needs the typed phrase `OVERRIDE GATE <strategy> <YYYY-MM-DD>`; it is stored
on the report and logged as a RULE VIOLATION (section 21).
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from decimal import Decimal

from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from app.config.schema import PlatformConfig
from app.core.timeutil import IST, to_ist
from app.db.models import EventLog, StrategyGateReport, StrategyRow, Trade

BASELINE = "pdh_pdl_breakout"


@dataclass
class GateResult:
    strategy_id: str
    passed: bool
    metrics: dict[str, object] = field(default_factory=dict)
    failures: list[str] = field(default_factory=list)


def _trades(s: Session, book: str, a: dt.datetime | None, b: dt.datetime) -> list[Trade]:
    q = select(Trade).where(Trade.book == book, Trade.exit_at <= b).order_by(Trade.exit_at)
    if a is not None:
        q = q.where(Trade.exit_at >= a)
    return list(s.scalars(q))


def _stats(ts: list[Trade]) -> tuple[Decimal | None, Decimal]:
    pnl = [t.net_pnl for t in ts]
    if not pnl:
        return None, Decimal(0)
    eq = peak = dd = Decimal(0)
    for x in pnl:
        eq += x
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
    return (sum(pnl, Decimal(0)) / len(pnl)).quantize(Decimal("0.01")), dd


def evaluate(db: Engine, cfg: PlatformConfig, sid: str, now: dt.datetime) -> GateResult:
    g = cfg.gate
    with Session(db) as s:
        ts = _trades(s, f"SHADOW:{sid}", None, now)
        start = ts[0].exit_at if ts else now
        exp, dd = _stats(ts)
        weeks = (now - start).days / 7
        base_exp = None
        if sid != BASELINE:
            base_exp, _ = _stats(_trades(s, f"SHADOW:{BASELINE}", start, now))
        inv = int(
            s.scalar(
                select(func.count(EventLog.id)).where(
                    EventLog.at >= start, EventLog.message.contains("INVARIANT")
                )
            )
            or 0
        )
        rec = int(
            s.scalar(
                select(func.count(EventLog.id)).where(
                    EventLog.at >= start,
                    EventLog.category == "RECONCILE",
                    EventLog.severity == "critical",
                )
            )
            or 0
        )
    limit = cfg.risk.capital_inr * Decimal(str(g.max_drawdown_pct_of_capital)) / 100
    r = GateResult(
        sid,
        False,
        {
            "trades": len(ts),
            "weeks": round(weeks, 1),
            "expectancy_inr": None if exp is None else str(exp),
            "baseline_expectancy_inr": None if base_exp is None else str(base_exp),
            "max_drawdown_inr": str(dd),
            "drawdown_limit_inr": str(limit),
            "invariant_violations": inv,
            "reconciliation_mismatches": rec,
            "net_pnl": str(sum((t.net_pnl for t in ts), Decimal(0))),
        },
    )
    if len(ts) < g.min_paper_trades:
        r.failures.append(f"{len(ts)} paper trades < {g.min_paper_trades}")
    if weeks < g.min_weeks:
        r.failures.append(f"{weeks:.1f} weeks < {g.min_weeks}")
    if g.require_positive_expectancy and (exp is None or exp <= 0):
        r.failures.append("expectancy after charges is not positive")
    if g.require_beats_baseline and sid != BASELINE:
        if base_exp is None:
            r.failures.append("no PDH/PDL baseline trades over the same period to compare")
        elif exp is None or exp <= base_exp:
            r.failures.append("does not beat the PDH/PDL baseline over the same period")
    if dd > limit:
        r.failures.append(f"max drawdown {dd} > {limit}")
    if inv > g.max_invariant_violations:
        r.failures.append(f"{inv} invariant violation(s)")
    if rec > g.max_reconciliation_mismatches:
        r.failures.append(f"{rec} reconciliation mismatch(es)")
    r.passed = not r.failures
    r.metrics["failures"] = r.failures
    return r


def record(
    db: Engine, cfg: PlatformConfig, r: GateResult, now: dt.datetime, instance_id: str
) -> None:
    """Store the report and set the strategy's gate status (an override stays until the
    strategy passes on its own)."""
    with Session(db) as s:
        row = s.get(StrategyRow, r.strategy_id)
        s.add(
            StrategyGateReport(
                strategy_id=r.strategy_id,
                book=f"SHADOW:{r.strategy_id}",
                evaluated_at=now,
                period_start=to_ist(now).date()
                - dt.timedelta(days=int(float(str(r.metrics["weeks"])) * 7)),
                period_end=to_ist(now).date(),
                thresholds=cfg.gate.model_dump(mode="json"),
                metrics=r.metrics,
                passed=r.passed,
            )
        )
        if row is not None:
            if r.passed:
                if row.gate_status != "passed":
                    row.gate_passed_on = to_ist(now).date()
                row.gate_status = "passed"
            elif row.gate_status != "overridden":
                row.gate_status, row.gate_passed_on = "failing", None
            row.updated_at = now
        s.add(
            EventLog(
                at=now,
                category="RISK",
                severity="info",
                instance_id=instance_id,
                message=f"gate {r.strategy_id}: {'PASSED' if r.passed else 'failing'}"
                + ("" if r.passed else " (" + "; ".join(r.failures[:3]) + ")"),
            )
        )
        s.commit()


def override_phrase(sid: str, now: dt.datetime) -> str:
    return f"OVERRIDE GATE {sid} {now.astimezone(IST):%Y-%m-%d}"


def override(db: Engine, sid: str, typed: str, by: str, now: dt.datetime, instance_id: str) -> bool:
    if typed.strip() != override_phrase(sid, now):
        return False
    with Session(db) as s:
        row = s.get(StrategyRow, sid)
        if row is None:
            return False
        row.gate_status, row.updated_at = "overridden", now
        last = s.scalar(
            select(StrategyGateReport)
            .where(StrategyGateReport.strategy_id == sid)
            .order_by(StrategyGateReport.id.desc())
        )
        if last is not None:
            last.overridden, last.override_phrase_logged = True, True
        s.add(
            EventLog(
                at=now,
                category="RISK",
                severity="critical",
                instance_id=instance_id,
                message=f"RULE VIOLATION: gate for {sid} overridden by {by}",
                data={"strategy": sid},
            )
        )
        s.commit()
    return True


def evaluate_all(db: Engine, cfg: PlatformConfig, now: dt.datetime) -> list[GateResult]:
    from app.strategies.registry import get_plugin

    out = []
    for e in cfg.strategies:
        cls = get_plugin(e.id)
        if cls is not None and cls.paper_only:
            continue  # the test pilot (D89) is never gated: it can never trade money
        r = evaluate(db, cfg, e.id, now)
        record(db, cfg, r, now, cfg.instance.instance_id)
        out.append(r)
    return out
