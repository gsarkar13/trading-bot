"""Go-live checklist and switch (D149): `sudo algo-tool golive [--enable | --disable]`.

    golive              what stands between the chosen strategies and real orders
    golive --enable     for each strategy in modes.live_strategies: the gate override
                        (you type the phrase; logged as a rule violation), then switch it
                        on and request LIVE. Outside market hours only.
    golive --disable    every strategy that requests LIVE or SEMI back to PAPER (no phrase)

Real orders still need, every trading day: the Flattrade login (automatic at 07:00) and
/arm in Telegram. A restart always comes back unarmed (invariant 10).
"""

from __future__ import annotations

import argparse
import datetime as dt
import sys
from collections.abc import Callable

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from app.config.schema import PlatformConfig
from app.core.timeutil import to_ist
from app.core.types import InstanceRole, Mode
from app.db.models import RiskState, StrategyRow

PASSED = ("passed", "overridden")


def market_hours(now: dt.datetime) -> bool:
    """Weekdays 08:30-15:45 IST: the engine may hold positions; no mode changes."""
    t = to_ist(now)
    return t.weekday() < 5 and dt.time(8, 30) <= t.time() < dt.time(15, 45)


def checklist(cfg: PlatformConfig, db: Engine) -> tuple[list[str], list[str]]:
    """(lines to print, blocking problems)."""
    out: list[str] = []
    bad: list[str] = []
    ic = cfg.instance
    ok = ic.instance_role is InstanceRole.EXECUTION
    out.append(f"{'✓' if ok else '✗'} host role: {ic.instance_role.value} ({ic.instance_id})")
    if not ok:
        bad.append("this host is not the execution host")
    ok = bool(ic.registered_static_ip)
    out.append(f"{'✓' if ok else '✗'} static IP registered in config/host.yaml")
    if not ok:
        bad.append("registered_static_ip is not set")
    ok = cfg.modes.global_ceiling is Mode.LIVE
    out.append(f"{'✓' if ok else '✗'} config ceiling: {cfg.modes.global_ceiling.value}")
    if not ok:
        bad.append("modes.global_ceiling is not LIVE")
    out.append(f"  execution broker: {', '.join(cfg.routing.execution)}")
    r = cfg.risk_for("REAL")
    if cfg.risk_real is None:
        bad.append("risk_real is not set: the real book would use the paper limits")
    tot = f"₹{r.max_total_loss_inr:,.0f}" if r.max_total_loss_inr is not None else "off"
    out.append(
        f"  real book: capital ₹{r.capital_inr:,.0f}, {r.max_lots} lot, risk/trade "
        f"₹{r.risk_per_trade_inr:,.0f}, max {r.max_concurrent_positions} open, "
        f"{r.max_trades_per_day} trades/day, total stop {tot}"
    )
    with Session(db) as s:
        rows = {x.id: x for x in s.scalars(select(StrategyRow))}
        tripped = list(
            s.scalars(
                select(RiskState).where(RiskState.book == "REAL", RiskState.tripped.is_(True))
            )
        )
        total = s.scalar(
            select(RiskState.realized_pnl).where(
                RiskState.book == "REAL", RiskState.period == "total"
            )
        )
    if not cfg.modes.live_strategies:
        bad.append("modes.live_strategies is empty")
    out.append("Strategies for real money:")
    for sid in cfg.modes.live_strategies:
        row = rows.get(sid)
        if row is None:
            out.append(f"  ✗ {sid}: no row (run init_db)")
            bad.append(f"{sid}: no strategies-table row")
            continue
        ready = row.active and row.requested_mode == "LIVE" and row.gate_status in PASSED
        out.append(
            f"  {'✓' if ready else '·'} {sid}: {'on' if row.active else 'OFF'}, requests "
            f"{row.requested_mode}, gate {row.gate_status}"
        )
    others = [
        x.id
        for x in rows.values()
        if x.requested_mode != "PAPER" and x.id not in cfg.modes.live_strategies
    ]
    if others:
        out.append(f"  ! also requesting real money: {', '.join(sorted(others))}")
    out.append(
        f"Real book so far: ₹{total or 0:,.2f} closed"
        + (
            f"; BREAKER: {'; '.join(t.tripped_reason or t.period for t in tripped)}"
            if tripped
            else ""
        )
    )
    return out, bad


def enable(
    cfg: PlatformConfig,
    db: Engine,
    now: dt.datetime,
    ask: Callable[[str], str],
    say: Callable[[str], None],
) -> int:
    # The plugins must be registered before "implemented" is judged: `algo-tool golive`
    # runs in a fresh process, where every strategy looked like a placeholder ("no code
    # yet") and switching it to LIVE was refused (same trap as D110).
    import app.strategies.plugins  # noqa: F401
    from app.engine.gate import override, override_phrase
    from app.engine.strategy_table import ChangeRefused, StrategyTable

    if market_hours(now):
        say("Refused: market hours (08:30-15:45 IST). Run it in the evening or before 08:30.")
        return 1
    table = StrategyTable(db, lambda _sid: False, cfg.instance.instance_id)
    iid = cfg.instance.instance_id
    failed = 0
    for sid in cfg.modes.live_strategies:
        with Session(db) as s:
            row = s.get(StrategyRow, sid)
            gate = row.gate_status if row else None
        if row is None:
            say(f"{sid}: no row; skipped")
            failed += 1
            continue
        if gate not in PASSED:
            phrase = override_phrase(sid, now)
            typed = ask(
                f"\n{sid} has not passed its gate. To let it trade real money anyway,\n"
                f"type exactly: {phrase}\n(Enter to skip) > "
            )
            if not typed.strip():
                say(f"{sid}: skipped, stays as it is")
                failed += 1
                continue
            if not override(db, sid, typed, "golive", now, iid):
                say(f"{sid}: phrase did not match; skipped")
                failed += 1
                continue
        try:
            table.set_active(sid, True, now, "golive")
            table.set_mode(sid, Mode.LIVE, now, "golive")
        except ChangeRefused as e:
            say(f"{sid}: {e}")
            failed += 1
            continue
        say(f"{sid}: on, requests LIVE")
    return 1 if failed else 0


def disable(cfg: PlatformConfig, db: Engine, now: dt.datetime, say: Callable[[str], None]) -> int:
    from app.engine.strategy_table import ChangeRefused, StrategyTable

    if market_hours(now):
        say("Market hours: use /ceiling PAPER in Telegram (takes effect at once) instead.")
        return 1
    table = StrategyTable(db, lambda _sid: False, cfg.instance.instance_id)
    with Session(db) as s:
        ids = [x.id for x in s.scalars(select(StrategyRow)) if x.requested_mode != "PAPER"]
    for sid in ids:
        try:
            table.set_mode(sid, Mode.PAPER, now, "golive --disable")
            say(f"{sid}: back to PAPER")
        except ChangeRefused as e:
            say(f"{sid}: {e}")
    if not ids:
        say("Nothing requests real money.")
    return 0


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - thin CLI
    from app.config.loader import load_config
    from app.db.session import make_engine

    ap = argparse.ArgumentParser(description=__doc__)
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--enable", action="store_true")
    g.add_argument("--disable", action="store_true")
    a = ap.parse_args(argv)
    cfg = load_config()
    db = make_engine(cfg.database.url, cfg.database.sqlite_busy_timeout_ms)
    now = dt.datetime.now(dt.UTC)
    rc = 0
    if a.enable:
        rc = enable(cfg, db, now, input, print)
    elif a.disable:
        rc = disable(cfg, db, now, print)
    lines, bad = checklist(cfg, db)
    print("\n" + "\n".join(lines))
    if bad:
        print("\nNot ready:\n  - " + "\n  - ".join(bad))
        return 1
    print(
        "\nEvery trading day: Flattrade logs in by itself at 07:00; then send /arm in "
        "Telegram\nand the code back (real money for that day only). /disarm or "
        "/ceiling PAPER stops it."
    )
    return rc


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
