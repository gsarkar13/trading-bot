"""The day's trade journal (D112): every trade with its number, strategy, contract, order
price vs fill (slippage), exit reason and P&L, then the totals, per strategy, and what
happened to the signals that did not trade.

Built after the close from the database (the trades table, the OPENED/CLOSED messages'
data from D111, the signals table). Two forms:
  * a compact Telegram message (category JOURNAL)
  * reports/journal/<date>.md, a full table, kept with the other reports

    sudo algo-tool journal                  # today's, printed (and the file rewritten)
    sudo algo-tool journal --date 2026-12-10
"""

from __future__ import annotations

import datetime as dt
from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from app.core.timeutil import IST, to_ist
from app.core.types import InstrumentKey
from app.db.models import EventLog, SignalRow, Trade

BOOKS = ("PAPER", "REAL")  # the portfolio books; shadow books and the test pilot are not


@dataclass
class Row:
    ref: str
    strategy: str
    book: str
    side: str
    contract: str
    qty: int
    opened: dt.datetime
    closed: dt.datetime
    entry: Decimal
    exit: Decimal
    entry_order: Decimal | None
    entry_ask: Decimal | None
    exit_order: Decimal | None
    exit_bid: Decimal | None
    reason: str
    net: Decimal
    gross: Decimal
    charges: Decimal

    @property
    def entry_slip(self) -> Decimal | None:
        return None if self.entry_ask is None else self.entry - self.entry_ask

    @property
    def exit_slip(self) -> Decimal | None:  # + = received less than the bid
        return None if self.exit_bid is None else self.exit_bid - self.exit


def _d(v: Any) -> Decimal | None:
    try:
        return None if v in (None, "", "None") else Decimal(str(v))
    except Exception:
        return None


def _bounds(day: dt.date) -> tuple[dt.datetime, dt.datetime]:
    a = dt.datetime.combine(day, dt.time(0, 0), IST).astimezone(dt.UTC)
    return a, a + dt.timedelta(days=1)


def _label(canon: str) -> str:
    from app.engine.engine import contract_label

    try:
        return contract_label(InstrumentKey.from_canonical(canon))
    except Exception:
        return canon


def rows(db: Engine, day: dt.date) -> list[Row]:
    from app.engine.engine import trade_ref

    a, b = _bounds(day)
    with Session(db) as s:
        trades = [
            t
            for t in s.scalars(
                select(Trade).where(Trade.exit_at >= a, Trade.exit_at < b).order_by(Trade.entry_at)
            )
            if t.book in BOOKS
        ]
        events: dict[tuple[str, str], dict[str, Any]] = {}
        for e in s.scalars(
            select(EventLog).where(
                EventLog.category.in_(("TRADE", "EXIT")), EventLog.at >= a, EventLog.at < b
            )
        ):
            d = e.data or {}
            uid = str(d.get("uid") or "")
            ev = str(d.get("event") or ("exit" if e.category == "EXIT" else ""))
            if uid and ev and (uid, ev) not in events:
                events[(uid, ev)] = d
    out = []
    for t in trades:
        o = events.get((t.position_uid, "opened"), {})
        c = events.get((t.position_uid, "closed"), {})
        x = events.get((t.position_uid, "exit"), {})
        ot = t.instrument_key.split("|")[4] if t.instrument_key.count("|") >= 4 else ""
        out.append(
            Row(
                ref=f"#{trade_ref(t.position_uid)}",
                strategy=t.strategy_id or "?",
                book=t.book,
                side=str(o.get("side") or ("BUY CALL" if ot == "CE" else "BUY PUT")),
                contract=_label(t.instrument_key),
                qty=t.qty,
                opened=t.entry_at,
                closed=t.exit_at,
                entry=t.entry_price,
                exit=t.exit_price,
                entry_order=_d(o.get("order")),
                entry_ask=_d(o.get("ask")),
                exit_order=_d(c.get("exit_order")),
                exit_bid=_d(c.get("exit_bid") or x.get("bid")),
                reason=str(c.get("reason") or x.get("reason") or "stop-loss order filled"),
                net=t.net_pnl,
                gross=t.gross_pnl,
                charges=t.charges_total,
            )
        )
    return out


def _reasons(outcome: str) -> list[str]:
    """'BLOCKED: a; b' -> ['a', 'b'] (a signal can be held back for several reasons)."""
    o = outcome or "?"
    if o.startswith("OPENED"):
        return ["traded"]
    if o.startswith("BLOCKED: "):
        return [x.strip()[:70] for x in o[len("BLOCKED: ") :].split("; ") if x.strip()]
    return [o[:70]]  # e.g. "SUPERSEDED by pivot_r1s1_15m"


def _signals(db: Engine, day: dt.date) -> Counter[tuple[str, str]]:
    """(strategy, outcome) counts: why each signal did or did not trade (D113)."""
    a, b = _bounds(day)
    out: Counter[tuple[str, str]] = Counter()
    with Session(db) as s:
        for r in s.scalars(
            select(SignalRow).where(SignalRow.created_at >= a, SignalRow.created_at < b)
        ):
            for why in _reasons(r.outcome or "?"):
                out[(r.strategy_id or "?", why)] += 1
    return out


def _r(v: Decimal | float | None, sign: bool = False) -> str:
    if v is None:
        return "-"
    return f"{float(v):+,.2f}" if sign else f"{float(v):,.2f}"


def _t(ts: dt.datetime) -> str:
    return f"{to_ist(ts):%H:%M}"


def summary(rs: list[Row]) -> dict[str, Any]:
    net = sum((r.net for r in rs), Decimal(0))
    wins = [r for r in rs if r.net > 0]
    slips = [r.entry_slip for r in rs if r.entry_slip is not None]
    xslips = [r.exit_slip for r in rs if r.exit_slip is not None]
    by: dict[str, list[Row]] = defaultdict(list)
    for r in rs:
        by[r.strategy].append(r)
    return {
        "trades": len(rs),
        "wins": len(wins),
        "net": net,
        "gross": sum((r.gross for r in rs), Decimal(0)),
        "charges": sum((r.charges for r in rs), Decimal(0)),
        "best": max(rs, key=lambda r: r.net) if rs else None,
        "worst": min(rs, key=lambda r: r.net) if rs else None,
        "entry_slip": (sum(slips, Decimal(0)) / len(slips)) if slips else None,
        "exit_slip": (sum(xslips, Decimal(0)) / len(xslips)) if xslips else None,
        "reasons": Counter(r.reason for r in rs),
        "by_strategy": {
            k: (len(v), sum((r.net for r in v), Decimal(0))) for k, v in sorted(by.items())
        },
    }


def telegram_text(day: dt.date, rs: list[Row], sig: Counter[tuple[str, str]]) -> str:
    s = summary(rs)
    head = f"📒 JOURNAL {day:%a %d %b}"
    if not rs:
        return head + "\nNo trades today." + _signal_line(sig)
    lines = [
        head,
        f"{s['trades']} trade(s) · {s['wins']} won · net ₹{_r(s['net'], True)} "
        f"(gross {_r(s['gross'], True)}, charges {_r(s['charges'])})",
    ]
    for r in rs[:15]:
        lines.append(
            f"{'✅' if r.net > 0 else '❌'} {r.ref} {_t(r.opened)}-{_t(r.closed)} {r.strategy}: "
            f"{r.side.split()[-1]} {r.contract} ₹{_r(r.entry)}→₹{_r(r.exit)} "
            f"{r.reason} · ₹{_r(r.net, True)}"
        )
    if len(rs) > 15:
        lines.append(f"… {len(rs) - 15} more in the file")
    lines.append(
        "Strategies: "
        + ", ".join(f"{k} {n}x ₹{_r(v, True)}" for k, (n, v) in s["by_strategy"].items())
    )
    if s["entry_slip"] is not None or s["exit_slip"] is not None:
        lines.append(
            f"Slippage avg: entry {_r(s['entry_slip'], True)} vs ask, "
            f"exit {_r(s['exit_slip'], True)} vs bid (₹/unit, + = cost)"
        )
    lines.append(_signal_line(sig).strip())
    lines.append(f"Full journal: reports/journal/{day}.md")
    return "\n".join(x for x in lines if x)


def _signal_line(sig: Counter[tuple[str, str]]) -> str:
    if not sig:
        return ""
    traded = sum(n for (_, why), n in sig.items() if why == "traded")
    why: Counter[str] = Counter()
    for (_, w), n in sig.items():
        if w != "traded":
            why[w] += n
    lines = [f"\nSignals not traded ({sum(why.values())}; traded {traded}):"]
    lines += [f"• {w}: {n}" for w, n in why.most_common(6)]
    if len(why) > 6:
        lines.append(f"• … {len(why) - 6} more reasons in the file")
    return "\n".join(lines) if why else f"\nSignals: {traded}, all traded"


def markdown(day: dt.date, rs: list[Row], sig: Counter[tuple[str, str]]) -> str:
    s = summary(rs)
    out = [f"# Trade journal {day:%A %d %B %Y}", ""]
    if not rs:
        out += ["No trades today.", ""]
    else:
        out += [
            "## Summary",
            "",
            "| Trades | Won | Lost | Net ₹ | Gross ₹ | Charges ₹ | Avg entry slippage | "
            "Avg exit slippage |",
            "|---:|---:|---:|---:|---:|---:|---:|---:|",
            f"| {s['trades']} | {s['wins']} | {s['trades'] - s['wins']} | {_r(s['net'], True)} | "
            f"{_r(s['gross'], True)} | {_r(s['charges'])} | {_r(s['entry_slip'], True)} | "
            f"{_r(s['exit_slip'], True)} |",
            "",
            "Exit reasons: " + ", ".join(f"{k} {n}" for k, n in s["reasons"].most_common()),
            "",
            "## Trades",
            "",
            "| # | Strategy | Book | In | Out | Side | Contract | Qty | Entry order | Ask | "
            "Filled | Slip | Exit order | Bid | Filled | Slip | Reason | Net ₹ |",
            "|---|---|---|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|",
        ]
        for r in rs:
            out.append(
                f"| {r.ref} | {r.strategy} | {r.book} | {_t(r.opened)} | {_t(r.closed)} | "
                f"{r.side} | {r.contract} | {r.qty} | {_r(r.entry_order)} | {_r(r.entry_ask)} | "
                f"{_r(r.entry)} | {_r(r.entry_slip, True)} | {_r(r.exit_order)} | "
                f"{_r(r.exit_bid)} | {_r(r.exit)} | {_r(r.exit_slip, True)} | {r.reason} | "
                f"{_r(r.net, True)} |"
            )
        out += ["", "## By strategy", "", "| Strategy | Trades | Net ₹ |", "|---|---:|---:|"]
        out += [f"| {k} | {n} | {_r(v, True)} |" for k, (n, v) in s["by_strategy"].items()]
        out.append("")
    if sig:
        out += ["## Signals", "", "| Strategy | Outcome | Count |", "|---|---|---:|"]
        out += [
            f"| {st} | {why} | {n} |"
            for (st, why), n in sorted(sig.items(), key=lambda x: (x[0][0], -x[1]))
        ]
        out.append("")
    out.append(
        "Slippage: entry = fill - ask at the decision; exit = bid when the exit was asked "
        "for - fill; ₹ per unit, + = cost."
    )
    return "\n".join(out) + "\n"


def write_and_send(db: Engine, day: dt.date, alerts: Any, out_dir: Path) -> Path:
    rs, sig = rows(db, day), _signals(db, day)
    out_dir.mkdir(parents=True, exist_ok=True)
    p = out_dir / f"{day}.md"
    p.write_text(markdown(day, rs, sig), encoding="utf-8")
    if alerts is not None:
        alerts.emit("info", "JOURNAL", telegram_text(day, rs, sig), {"day": str(day)})
    return p


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - reads the server DB
    import argparse

    from app.config.loader import load_config
    from app.db.session import make_engine

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--date", type=dt.date.fromisoformat, default=dt.datetime.now(IST).date())
    a = ap.parse_args(argv)
    cfg = load_config()
    db = make_engine(cfg.database.url, cfg.database.sqlite_busy_timeout_ms)
    p = write_and_send(db, a.date, None, Path("reports") / "journal")
    print(p.read_text(encoding="utf-8"))
    return 0
