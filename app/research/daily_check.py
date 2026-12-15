"""Daily check (D90): after the close, what the paper engine really did today against what
the backtester does on today's own candles.

    python -m app.tools.daily_check                  (today)
    python -m app.tools.daily_check --date 2026-12-08

Runs automatically at the end of the engine's day (after the journal and the gate). For
every active strategy (the test pilot excepted) it backtests today with the stored
1-minute candles, then matches the backtest's trades with the strategy's real SHADOW-book
trades on (entry minute, direction) and checks the exit type and time. Prices are not
compared: paper fills use real option quotes, the backtest a model. Each difference is
explained from the engine's signal record (e.g. "blocked: spread 2.1% > 1.5%") and the
backtester's rejection log.

Also counted: today's warnings/critical alerts, positions left open, and the test
pilot's trades. One summary goes to Telegram (category CHECK); the details go to
reports/daily_check/<date>.json.
"""

from __future__ import annotations

import datetime as dt
import json
from collections import Counter
from pathlib import Path
from typing import Any, Literal

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from app.config.loader import REPO_ROOT, trade_config_hash
from app.config.schema import PlatformConfig
from app.core.timeutil import IST, to_ist
from app.db.models import EventLog, SignalRow, StrategyRow
from app.db.models import Position as PositionRow
from app.db.models import Trade as TradeRow
from app.research.backtest import BookSpec, Pricer, build_views, simulate
from app.research.contracts import ExpiryCalendar, load_specs
from app.research.costs import ChargesTable
from app.research.dataset import load_dataset
from app.research.twin import TwinTrade, U, _bt_trades, _exit_class, _maker, compare
from app.strategies.registry import get_plugin

# differences that point at a possible bug (the others are explained by a rule or data)
SERIOUS = ("ENGINE_NO_SIGNAL", "BACKTEST_NO_SIGNAL", "EXIT_TYPE_DIFFERS", "EXIT_TIME_DIFFERS")


def explain_exit_times(db: Engine, day: dt.date, diffs: list[Any]) -> list[Any]:
    """An exit that came later in paper than in the backtest: was the level touched only
    by a wick the live feed never saw? Compare, at the backtest's exit minute, the official
    1-minute candle (what the backtest used) with the candle built from the live feed
    (what the engine saw) (D112)."""
    from dataclasses import replace

    from app.data.store import load_bars
    from app.research.dataset import HIST_SOURCES

    hist = {b.ts: b for b in load_bars(db, "INDEX|NIFTY", "1m", HIST_SOURCES, day, day)}
    live = {
        b.ts: b for b in load_bars(db, "INDEX|NIFTY", "1m", ("flattrade_ws", "fyers_ws"), day, day)
    }
    out = []
    for d in diffs:
        e, b = d.engine, d.backtest
        late = (
            e is not None
            and b is not None
            and e.exit_minute is not None
            and b.exit_minute is not None
            and (e.exit_minute - b.exit_minute).total_seconds() > 60
        )
        if not late:
            out.append(d)
            continue
        m = b.exit_minute
        off, lv = hist.get(m), live.get(m)
        if off is None or lv is None:
            out.append(d)
            continue
        wick = max(off.high - lv.high, lv.low - off.low)
        rng = (
            f"at {to_ist(m):%H:%M} official candle {off.low:.2f}-{off.high:.2f}, "
            f"live feed {lv.low:.2f}-{lv.high:.2f}"
        )
        if wick > 0.01:
            out.append(
                replace(
                    d,
                    category="FEED_MISSED_WICK",
                    detail=f"{d.detail} ({rng}: the feed missed a {wick:.1f}-pt wick)",
                )
            )
        else:
            out.append(replace(d, detail=f"{d.detail} ({rng}: same range, look into it)"))
    return out


def _day_bounds(day: dt.date) -> tuple[dt.datetime, dt.datetime]:
    a = dt.datetime.combine(day, dt.time(0, 0), IST).astimezone(dt.UTC)
    return a, a + dt.timedelta(days=1)


def _active_ids(db: Engine) -> list[str]:
    import app.strategies.plugins  # noqa: F401 - registers every plugin

    with Session(db) as s:
        rows = list(s.scalars(select(StrategyRow).where(StrategyRow.active.is_(True))))
    out = []
    for r in rows:
        cls = get_plugin(r.id)
        if cls is not None and not cls.paper_only:
            out.append(r.id)
    return sorted(out)


def _exits(db: Engine, a: dt.datetime, b: dt.datetime) -> dict[str, tuple[str, dt.datetime]]:
    out: dict[str, tuple[str, dt.datetime]] = {}
    with Session(db) as s:
        q = select(EventLog).where(EventLog.category == "EXIT", EventLog.at >= a, EventLog.at < b)
        for e in s.scalars(q):
            d = e.data or {}
            uid = str(d.get("uid") or "")
            if uid and uid not in out:
                out[uid] = (str(d.get("reason") or "?"), e.at)
    return out


def _real_trades(
    db: Engine, day: dt.date, book_like: str
) -> tuple[list[TwinTrade], list[TradeRow]]:
    a, b = _day_bounds(day)
    exits = _exits(db, a, b)
    with Session(db) as s:
        rows = list(
            s.scalars(
                select(TradeRow).where(
                    TradeRow.book.like(book_like), TradeRow.entry_at >= a, TradeRow.entry_at < b
                )
            )
        )
    out = []
    for r in rows:
        parts = r.instrument_key.split("|")
        ot = parts[4] if len(parts) > 4 else "?"
        reason, at = exits.get(r.position_uid, ("broker stop (backstop)", r.exit_at))
        out.append(
            TwinTrade(
                strategy=r.strategy_id or "?",
                direction="LONG_CE" if ot == "CE" else "LONG_PE",
                entry_minute=r.entry_at.replace(second=0, microsecond=0),
                exit_minute=at.replace(second=0, microsecond=0),
                exit_class=_exit_class(reason),
                exit_detail=reason,
                strike=float(parts[3]) if len(parts) > 3 else None,
                expiry=parts[2] if len(parts) > 2 else None,
                entry_premium=float(r.entry_price),
                exit_premium=float(r.exit_price),
                net_1lot=float(r.net_pnl),
                entry_index=None,
                exit_index=None,
            )
        )
    return out, rows


def _signal_outcomes(db: Engine, day: dt.date) -> dict[tuple[str, dt.datetime], str]:
    a, b = _day_bounds(day)
    out: dict[tuple[str, dt.datetime], str] = {}
    with Session(db) as s:
        q = select(SignalRow).where(SignalRow.created_at >= a, SignalRow.created_at < b)
        for r in s.scalars(q):
            at = (r.inputs or {}).get("signal_at")
            if not at:
                continue
            ck = r.checklist or {}
            shadow = ck.get("shadow")
            if shadow == "OPENED":
                fate = "OPENED"
            elif shadow in ("POSITION_OPEN", "COOLDOWN", "MAX_TRADES_PER_DAY"):
                fate = f"BLOCKED: shadow {str(shadow).lower()}"
            else:
                fate = r.outcome or "?"
            ts = dt.datetime.fromisoformat(str(at)).astimezone(dt.UTC)
            out[(r.strategy_id, ts)] = fate
    return out


def execution_quality(db: Engine, day: dt.date) -> dict[str, Any]:
    """Slippage against the quote at the decision, and entries that never filled.

    Entry slippage = fill - the ask when the engine decided (₹ per unit; + = paid more).
    Exit slippage = the bid when the exit was requested - fill (+ = received less).
    A missed entry: a position opened today that never bought anything (the entry gave
    up after its re-prices / the max slippage)."""
    from decimal import Decimal

    a, b = _day_bounds(day)
    exits: dict[str, Decimal] = {}
    with Session(db) as s:
        for e in s.scalars(
            select(EventLog).where(EventLog.category == "EXIT", EventLog.at >= a, EventLog.at < b)
        ):
            d = e.data or {}
            if d.get("uid") and d.get("bid") not in (None, "None"):
                exits.setdefault(str(d["uid"]), Decimal(str(d["bid"])))
        pos = list(
            s.scalars(
                select(PositionRow).where(PositionRow.opened_at >= a, PositionRow.opened_at < b)
            )
        )
        sigs = {
            r.signal_uid: r.checklist or {}
            for r in s.scalars(
                select(SignalRow).where(SignalRow.created_at >= a, SignalRow.created_at < b)
            )
        }
        traded = {
            t.position_uid: t
            for t in s.scalars(
                select(TradeRow).where(TradeRow.entry_at >= a, TradeRow.entry_at < b)
            )
        }
    out: dict[str, Any] = {}
    for book in sorted({_book_kind(p.book) for p in pos}):
        mine = [p for p in pos if _book_kind(p.book) == book]
        ent, ext, ent_pct = [], [], []
        missed = 0
        for p in mine:
            t = traded.get(p.position_uid)
            if t is None:
                if p.state == "CLOSED" and not p.qty_open:
                    missed += 1
                continue
            ask = sigs.get(p.signal_uid or "", {}).get("ask")
            if ask not in (None, "None"):
                q = Decimal(str(ask))
                slip = t.entry_price - q
                ent.append(float(slip))
                ent_pct.append(float(slip / q * 100) if q else 0.0)
            bid = exits.get(p.position_uid)
            if bid is not None:
                ext.append(float(bid - t.exit_price))
        out[book] = {
            "filled": len([p for p in mine if p.position_uid in traded]),
            "missed_entries": missed,
            "avg_entry_slippage_inr": round(sum(ent) / len(ent), 2) if ent else None,
            "avg_entry_slippage_pct": round(sum(ent_pct) / len(ent_pct), 2) if ent_pct else None,
            "avg_exit_slippage_inr": round(sum(ext) / len(ext), 2) if ext else None,
        }
    return out


def _book_kind(book: str) -> str:
    return "SHADOW" if book.startswith("SHADOW:") else book


def backtest(
    db: Engine, cfg: PlatformConfig, sids: list[str], a: dt.date, b: dt.date
) -> tuple[list[TwinTrade], list[tuple[str, dt.datetime, str]], list[dt.date]] | None:
    """The backtester on the stored candles of [a, b] (45 days' warm-up before a), one
    book per strategy. Returns (trades, rejections, trading days) or None without data."""
    import app.strategies.plugins  # noqa: F401 - registers every plugin

    ds = load_dataset(
        db,
        (U,),
        a - dt.timedelta(days=45),
        b,
        with_options=False,
        on_expiry_day=cfg.contracts.nifty_expiry_day,
    )
    ud = ds.per_underlying[U]
    days = [d for d in ud.trading_days if a <= d <= b]
    if not days:
        return None
    specs = load_specs(REPO_ROOT / "config" / "contracts.yaml")
    cal = ExpiryCalendar(specs[U], ud.trading_days)
    s1 = cfg.strategy_params("ema200_hammer_rvol_oi")
    views = build_views(
        ud,
        cal,
        getattr(s1, "oi_window_min", 15),
        getattr(s1, "oi_strikes_each_side", 5),
        cfg.freshness.max_chain_age_s,
        getattr(s1, "futures_roll_days_before_expiry", 3),
        vix_prior=ds.vix_prior_close,
    )
    pricer = Pricer(cfg, ds, specs, {U: cal}, ChargesTable(REPO_ROOT / "config" / "charges.yaml"))
    books = []
    for sid in sids:
        cls = get_plugin(sid)
        assert cls is not None
        books.append(
            BookSpec(sid, sid, _maker(cls, cfg.strategy_params(sid), trade_config_hash(cfg, sid)))
        )
    rej: list[tuple[str, dt.datetime, str]] = []
    results = simulate(cfg, ds, books, {U: views}, pricer, a, b, reject_log=rej)
    return _bt_trades(results), rej, days


def run_daily_check(db: Engine, cfg: PlatformConfig, day: dt.date) -> dict[str, Any]:
    sids = _active_ids(db)
    got = backtest(db, cfg, sids, day, day)
    if got is None or day not in got[2]:
        return {"day": str(day), "skipped": "no NIFTY candles stored for this day"}
    bt, rej, _ = got
    real, _ = _real_trades(db, day, "SHADOW:%")
    real = [t for t in real if t.strategy in sids]
    diffs = compare(
        real,
        bt,
        _signal_outcomes(db, day),
        {(bk, at): why for bk, at, why in rej},
        tol_inr=1e12,  # prices are not compared: real quotes vs the model
        check_strike=False,
    )
    diffs = explain_exit_times(db, day, diffs)
    a, b = _day_bounds(day)
    with Session(db) as s:
        alerts = Counter(
            f"{e.severity} {e.category}: {(e.message or '')[:80]}"
            for e in s.scalars(
                select(EventLog).where(
                    EventLog.at >= a,
                    EventLog.at < b,
                    EventLog.severity.in_(("warn", "critical")),
                    EventLog.category != "CHECK",
                )
            )
        )
        left_open = [
            f"{p.book} {p.instrument_key}"
            for p in s.scalars(
                select(PositionRow).where(
                    PositionRow.opened_at >= a,
                    PositionRow.opened_at < b,
                    PositionRow.state != "CLOSED",
                    PositionRow.qty_open > 0,
                )
            )
        ]
    test, _ = _real_trades(db, day, "TEST")
    paper, _ = _real_trades(db, day, "PAPER")
    problems = [d for d in diffs if d.kind != "MATCH"]
    serious = [d for d in problems if d.category in SERIOUS]
    summary: dict[str, Any] = {
        "day": str(day),
        "strategies": sids,
        "compared": len(diffs),
        "matched": len(diffs) - len(problems),
        "categories": dict(Counter(d.category for d in problems).most_common()),
        "serious": len(serious),
        "alerts": dict(alerts.most_common(20)),
        "left_open": left_open,
        "paper_book": {
            "trades": len(paper),
            "net": round(sum(t.net_1lot or 0 for t in paper), 2),
        },
        "test_pilot": {
            "trades": len(test),
            "net": round(sum(t.net_1lot or 0 for t in test), 2),
            "exits": dict(Counter(t.exit_class for t in test)),
        },
        "execution": execution_quality(db, day),
        "differences": [d.row() for d in problems],
    }
    return summary


def message(s: dict[str, Any]) -> tuple[Literal["info", "warn"], str]:
    """(level, text) for Telegram."""
    day = dt.date.fromisoformat(s["day"])
    head = f"Daily check {day:%a %d %b}: "
    if s.get("skipped"):
        return "info", head + s["skipped"] + "."
    n, m = s["compared"], s["matched"]
    lines = [
        head
        + (
            f"paper vs backtest on today's candles: {m} of {n} trade(s) match."
            if n
            else "no trades in paper or in the backtest today."
        )
    ]
    for d in s["differences"][:4]:
        t = d["engine"] or d["backtest"] or {}
        when = (t.get("entry_minute") or "")[-5:]
        lines.append(f"• {d['strategy']} {when}: {d['detail'][:200]}")
    if len(s["differences"]) > 4:
        lines.append(f"• … {len(s['differences']) - 4} more")
    if s["alerts"]:
        lines.append(f"Warnings/critical alerts today: {sum(s['alerts'].values())}.")
    if s["left_open"]:
        lines.append(f"⚠ still open after the close: {', '.join(s['left_open'][:3])}")
    ex = s.get("execution", {}).get("PAPER") or s.get("execution", {}).get("SHADOW")
    if ex and ex["filled"] + ex["missed_entries"]:
        slip = ex["avg_entry_slippage_inr"]
        lines.append(
            f"Entries: {ex['filled']} filled"
            + (
                f", avg ₹{slip:+.2f} vs the quote ({ex['avg_entry_slippage_pct']:+.2f}%)"
                if slip is not None
                else ""
            )
            + f"; {ex['missed_entries']} not filled."
        )
    tp = s["test_pilot"]
    if tp["trades"]:
        lines.append(f"Test pilot: {tp['trades']} trade(s), exits {tp['exits']}.")
    lines.append(f"Details: reports/daily_check/{s['day']}.json")
    bad = s["serious"] or s["left_open"] or any(k.startswith("critical") for k in s["alerts"])
    return ("warn" if bad else "info"), "\n".join(lines)


def write(s: dict[str, Any], out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    p = out_dir / f"{s['day']}.json"
    p.write_text(json.dumps(s, indent=1, default=str), encoding="utf-8")
    return p


def run_and_report(db: Engine, cfg: PlatformConfig, day: dt.date, alerts: Any) -> dict[str, Any]:
    """The end-of-day step: run, write the file, emit one CHECK alert (to Telegram)."""
    s = run_daily_check(db, cfg, day)
    write(s, REPO_ROOT / "reports" / "daily_check")
    level, text = message(s)
    alerts.emit(level, "CHECK", text, {"day": s["day"], "serious": s.get("serious", 0)})
    return s
