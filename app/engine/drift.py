"""Drift monitor (D94): pause a strategy whose live (paper) results have fallen clearly
below what its backtest expects.

After each trading day, for every active strategy with at least `n` paper trades in its
SHADOW book: the average net ₹ per lot of its last `n` trades is compared with the
backtest of the same strategy over the last `lookback_days` trading days of stored
candles. The strategy is switched OFF (logged, Telegram) when both hold:
  * its live average is below zero, and
  * it is more than `z` standard errors below the backtest's average
    (backtest mean - z x backtest std / sqrt(n)).
A losing streak that is normal for the strategy does not trip it; a strategy that has
stopped working does. The trader switches it back on in the Strategies tab.
"""

from __future__ import annotations

import datetime as dt
import math
import statistics
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from app.config.loader import REPO_ROOT
from app.config.schema import PlatformConfig
from app.core.timeutil import IST
from app.db.models import Trade as TradeRow
from app.research.contracts import load_specs


@dataclass
class DriftResult:
    strategy: str
    live_n: int
    live_mean: float | None
    bt_n: int
    bt_mean: float | None
    floor: float | None  # bt_mean - z * bt_std / sqrt(n)
    paused: bool
    note: str

    def row(self) -> dict[str, Any]:
        return self.__dict__.copy()


def _live(db: Engine, sid: str, until: dt.datetime, n: int) -> list[float]:
    lot = load_specs(REPO_ROOT / "config" / "contracts.yaml")["NIFTY"]
    with Session(db) as s:
        rows = list(
            s.scalars(
                select(TradeRow)
                .where(TradeRow.book == f"SHADOW:{sid}", TradeRow.exit_at < until)
                .order_by(TradeRow.exit_at.desc())
                .limit(n)
            )
        )
    out = []
    for r in rows:
        size, _ = lot.lot_size(r.entry_at.date())
        lots = max(1, r.qty // size) if size else 1
        out.append(float(r.net_pnl) / lots)
    return out


def check_drift(
    db: Engine,
    cfg: PlatformConfig,
    day: dt.date,
    n: int = 20,
    lookback_days: int = 170,
    z: float = 2.0,
    apply: bool = True,
) -> list[DriftResult]:
    from app.engine.strategy_table import StrategyTable
    from app.research.daily_check import _active_ids, backtest

    sids = _active_ids(db)
    until = dt.datetime.combine(day + dt.timedelta(days=1), dt.time(0), IST)
    live = {sid: _live(db, sid, until, n) for sid in sids}
    ready = [sid for sid in sids if len(live[sid]) >= n]
    out: list[DriftResult] = []
    for sid in sids:
        if sid not in ready:
            out.append(
                DriftResult(sid, len(live[sid]), None, 0, None, None, False, f"under {n} trades")
            )
    if not ready:
        return out
    # ~120 trading days of backtest, ending yesterday (today's trades are in the live set)
    got = backtest(db, cfg, ready, day - dt.timedelta(days=lookback_days), day)
    trades = got[0] if got else []
    table = StrategyTable(db, lambda sid: False, cfg.instance.instance_id)
    now = dt.datetime.now(dt.UTC)
    for sid in ready:
        bt = [t.net_1lot for t in trades if t.strategy == sid and t.net_1lot is not None]
        lm = statistics.fmean(live[sid])
        if len(bt) < n:
            out.append(DriftResult(sid, n, lm, len(bt), None, None, False, "backtest too thin"))
            continue
        bm, bs = statistics.fmean(bt), statistics.pstdev(bt)
        floor = bm - z * bs / math.sqrt(n)
        drift = lm < 0 and lm < floor
        note = (
            f"last {n} paper trades average ₹{lm:+.0f}/lot; the backtest expects ₹{bm:+.0f} "
            f"(₹{floor:+.0f} is the lowest normal)"
        )
        if drift and apply:
            table.set_active(sid, False, now, "auto: drift monitor (D94)")
        out.append(DriftResult(sid, n, lm, len(bt), bm, floor, drift, note))
    return out


def report(results: list[DriftResult], alerts: Any) -> None:
    for r in results:
        if r.paused:
            alerts.emit(
                "warn",
                "CHECK",
                f"⏸ {r.strategy} switched OFF by the drift monitor: {r.note}. "
                "Switch it back on in the Strategies tab if you disagree.",
                {"strategy": r.strategy},
            )
