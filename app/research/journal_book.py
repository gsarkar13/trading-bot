"""The detailed trading journal (D114): every day's full record, for the trader, for Excel
and for an AI.

One function builds a day (`day_detail`); everything else is a view of it:
  * the dashboard's Journal screen (GET /api/journal/day)
  * an Excel workbook over a date range, one sheet per table (GET /api/journal/xlsx)
  * an "AI pack": one JSON file with the instructions written into it plus the days, to
    give to any AI by hand (GET /api/journal/ai-pack)
  * the automatic AI review (`run_ai_review`, weekly after Friday's close or on demand):
    the same pack sent to the configured AI provider; the answer is saved under
    reports/ai_review/ and summarised to Telegram. Advisory only: nothing it says changes
    a setting or touches an order (invariant 9).
No secret is in any of it (invariant 18): trades, signals, prices, settings without keys.
"""

from __future__ import annotations

import datetime as dt
import io
import json
from collections import Counter
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from app.core.timeutil import IST, in_session, to_ist
from app.db.models import EventLog, SignalRow, StrategyRow, Trade

PACK_FORMAT = "algo-journal-ai-pack/1"
REPORTS = Path("reports")

AI_INSTRUCTIONS = """\
You are reviewing the trading journal of an intraday NIFTY options-buying system (paper
trading now, real money later). Every strategy buys a call (LONG_CE) or a put (LONG_PE)
when its rule fires on the NIFTY index; stop and target are NIFTY levels; everything is
squared off at 15:10 IST. Each strategy also has its own SHADOW book that takes every one
of its signals, so its own record is complete even when the shared PAPER book was busy.
The "daily_check" of each day replays the backtest on that day's candles and lists where
paper and backtest differ.

Analyse thoroughly and answer in the JSON schema you are given:
1. Per strategy: trades, win rate, P&L, expectancy, how it compares with its backtest,
   time-of-day and market-condition patterns (trend/range day, gap, VIX), exit reasons.
   Say which look healthy, which are drifting, which should be paused or changed, and why.
2. Execution: entry slippage (fill - ask), exit slippage (bid - fill), missed entries,
   reprices. Is the entry/exit order logic costing money?
3. Bugs and data problems: paper vs backtest differences, signals blocked for odd
   reasons, alerts, anything inconsistent. Point to the day, strategy and trade number.
4. Concrete, testable changes, most valuable first, each with the evidence, the expected
   effect and how to verify it in the backtest lab before using it.
Be specific and quantitative; say "not enough data" where a sample is too small (fewer
than ~20 trades). Never suggest more risk to win back losses.
"""

AI_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "strategies": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "strategy": {"type": "string"},
                    "verdict": {"type": "string"},
                    "evidence": {"type": "string"},
                },
                "required": ["strategy", "verdict", "evidence"],
            },
        },
        "execution": {"type": "string"},
        "bugs": {"type": "array", "items": {"type": "string"}},
        "changes": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["summary", "strategies", "execution", "bugs", "changes"],
}


def _bounds(day: dt.date) -> tuple[dt.datetime, dt.datetime]:
    a = dt.datetime.combine(day, dt.time(0, 0), IST).astimezone(dt.UTC)
    return a, a + dt.timedelta(days=1)


def _f(v: Any) -> float | None:
    try:
        return None if v is None or v == "" else round(float(v), 2)
    except (TypeError, ValueError):
        return None


def _hm(ts: dt.datetime | None) -> str | None:
    return None if ts is None else f"{to_ist(ts):%H:%M}"


def market(db: Engine, day: dt.date) -> dict[str, Any]:
    """Each index's day: open/high/low/close, range, change vs the previous close."""
    from app.data.store import load_bars
    from app.research.dataset import SOURCES

    out: dict[str, Any] = {}
    for u in ("NIFTY", "BANKNIFTY", "INDIAVIX"):
        bars = [
            b
            for b in load_bars(db, f"INDEX|{u}", "1m", SOURCES, day - dt.timedelta(days=7), day)
            if in_session(b.ts)
        ]
        today = [b for b in bars if to_ist(b.ts).date() == day]
        if not today:
            continue
        prev = [b for b in bars if to_ist(b.ts).date() < day]
        pc = prev[-1].close if prev else None
        o, c = today[0].open, today[-1].close
        h, lo = max(b.high for b in today), min(b.low for b in today)
        out[u] = {
            "open": round(o, 2),
            "high": round(h, 2),
            "low": round(lo, 2),
            "close": round(c, 2),
            "range_pts": round(h - lo, 2),
            "change_pct": round((c - pc) / pc * 100, 2) if pc else None,
            "gap_pct": round((o - pc) / pc * 100, 2) if pc else None,
            "close_in_range_pct": round((c - lo) / (h - lo) * 100) if h > lo else None,
        }
    return out


def trades(db: Engine, day: dt.date) -> list[dict[str, Any]]:
    """Every closed trade of the day in every book but the test pilot, with the order /
    quote / fill detail of D111-D112 where it was recorded."""
    from app.engine.engine import trade_ref
    from app.engine.trade_journal import _label

    a, b = _bounds(day)
    with Session(db) as s:
        rows = list(
            s.scalars(
                select(Trade).where(Trade.exit_at >= a, Trade.exit_at < b).order_by(Trade.entry_at)
            )
        )
        ev: dict[tuple[str, str], dict[str, Any]] = {}
        for e in s.scalars(
            select(EventLog).where(
                EventLog.category.in_(("TRADE", "EXIT")), EventLog.at >= a, EventLog.at < b
            )
        ):
            d = e.data or {}
            uid, kind = str(d.get("uid") or ""), str(d.get("event") or e.category.lower())
            if uid and (uid, kind) not in ev:
                ev[(uid, kind)] = d
    out = []
    for t in rows:
        if t.book == "TEST":
            continue
        o, c, x = (ev.get((t.position_uid, k), {}) for k in ("opened", "closed", "exit"))
        ask, fill = _f(o.get("ask")), _f(t.entry_price)
        bid, xfill = _f(c.get("exit_bid") or x.get("bid")), _f(t.exit_price)
        out.append(
            {
                "ref": f"#{trade_ref(t.position_uid)}",
                "uid": t.position_uid,
                "book": t.book,
                "strategy": t.strategy_id,
                "contract": _label(t.instrument_key),
                "qty": t.qty,
                "in": _hm(t.entry_at),
                "out": _hm(t.exit_at),
                "hold_min": int((t.exit_at - t.entry_at).total_seconds() // 60),
                "entry_order": _f(o.get("order")),
                "entry_ask": ask,
                "entry_fill": fill,
                "entry_slip": round(fill - ask, 2) if ask and fill else None,
                "reprices": o.get("reprices"),
                "index_at_entry": _f(o.get("index")),
                "stop_index": _f(o.get("stop")),
                "target_index": _f(o.get("target")),
                "exit_order": _f(c.get("exit_order")),
                "exit_bid": bid,
                "exit_fill": xfill,
                "exit_slip": round(bid - xfill, 2) if bid and xfill else None,
                "index_at_exit": _f(c.get("index") or x.get("spot")),
                "reason": c.get("reason") or x.get("reason") or "stop-loss order filled",
                "gross": _f(t.gross_pnl),
                "charges": _f(t.charges_total),
                "net": _f(t.net_pnl),
            }
        )
    return out


def signals(db: Engine, day: dt.date) -> list[dict[str, Any]]:
    from app.engine.trade_journal import _reasons

    a, b = _bounds(day)
    out = []
    with Session(db) as s:
        for r in s.scalars(
            select(SignalRow)
            .where(SignalRow.created_at >= a, SignalRow.created_at < b)
            .order_by(SignalRow.created_at)
        ):
            ck = r.checklist or {}
            inp = r.inputs or {}
            out.append(
                {
                    "time": _hm(r.created_at),
                    "strategy": r.strategy_id,
                    "direction": inp.get("direction") or ck.get("direction"),
                    "traded": (r.outcome or "").startswith("OPENED"),
                    "reasons": _reasons(r.outcome or "?"),
                    "shadow": ck.get("shadow"),
                    "contract": ck.get("contract"),
                    "reference": _f(inp.get("reference") or ck.get("reference")),
                    "stop": _f(inp.get("stop") or ck.get("stop")),
                    "target": _f(inp.get("target") or ck.get("target")),
                    "checklist": {k: v for k, v in ck.items() if k not in ("shadow", "contract")},
                }
            )
    return out


def alerts(db: Engine, day: dt.date) -> list[dict[str, Any]]:
    a, b = _bounds(day)
    with Session(db) as s:
        return [
            {"time": _hm(e.at), "level": e.severity, "category": e.category, "message": e.message}
            for e in s.scalars(
                select(EventLog)
                .where(
                    EventLog.at >= a,
                    EventLog.at < b,
                    EventLog.severity.in_(("warn", "critical")),
                )
                .order_by(EventLog.at)
            )
        ]


def summarise(ts: list[dict[str, Any]]) -> dict[str, Any]:
    """Per book, and per strategy from its own shadow book."""
    books: dict[str, dict[str, Any]] = {}
    for t in ts:
        key = t["book"] if not str(t["book"]).startswith("SHADOW:") else "SHADOW"
        b = books.setdefault(key, {"trades": 0, "wins": 0, "net": 0.0, "charges": 0.0})
        b["trades"] += 1
        b["wins"] += 1 if (t["net"] or 0) > 0 else 0
        b["net"] = round(b["net"] + (t["net"] or 0), 2)
        b["charges"] = round(b["charges"] + (t["charges"] or 0), 2)
    strat: dict[str, dict[str, Any]] = {}
    for t in ts:
        if not str(t["book"]).startswith("SHADOW:"):
            continue
        st = strat.setdefault(
            str(t["strategy"]), {"trades": 0, "wins": 0, "net": 0.0, "reasons": Counter()}
        )
        st["trades"] += 1
        st["wins"] += 1 if (t["net"] or 0) > 0 else 0
        st["net"] = round(st["net"] + (t["net"] or 0), 2)
        st["reasons"][t["reason"]] += 1
    for st in strat.values():
        st["reasons"] = dict(st["reasons"])
    return {"books": books, "strategies": strat}


def day_detail(db: Engine, day: dt.date, reports: Path = REPORTS) -> dict[str, Any]:
    ts = trades(db, day)
    check_file = reports / "daily_check" / f"{day}.json"
    try:
        check = json.loads(check_file.read_text(encoding="utf-8")) if check_file.exists() else None
    except (OSError, ValueError):
        check = None
    with Session(db) as s:
        states = [
            {"id": r.id, "active": r.active, "mode": r.requested_mode, "gate": r.gate_status}
            for r in s.scalars(select(StrategyRow).order_by(StrategyRow.priority))
            if r.code_status == "implemented"
        ]
    return {
        "date": day.isoformat(),
        "weekday": f"{day:%A}",
        "market": market(db, day),
        "summary": summarise(ts),
        "trades": ts,
        "signals": signals(db, day),
        "daily_check": check,
        "alerts": alerts(db, day),
        "strategy_states_now": states,
    }


def trading_days(db: Engine, a: dt.date, b: dt.date) -> list[dt.date]:
    """Days in [a, b] with trades or signals (so holidays and idle days are skipped)."""
    lo, _ = _bounds(a)
    _, hi = _bounds(b)
    with Session(db) as s:
        got = {
            to_ist(t).date()
            for (t,) in s.execute(
                select(SignalRow.created_at).where(
                    SignalRow.created_at >= lo, SignalRow.created_at < hi
                )
            )
        }
        got |= {
            to_ist(t).date()
            for (t,) in s.execute(
                select(Trade.exit_at).where(Trade.exit_at >= lo, Trade.exit_at < hi)
            )
        }
    return sorted(got)


# ---------------------------------------------------------------- views
def xlsx(days: list[dict[str, Any]]) -> bytes:
    """One sheet per table; dates in every row so the sheets can be filtered/pivoted."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    head = PatternFill("solid", fgColor="1E2A4A")

    def sheet(title: str, rows: list[dict[str, Any]], first: bool = False) -> None:
        ws = wb.active if first else wb.create_sheet(title)
        assert ws is not None
        ws.title = title
        cols: list[str] = []
        for r in rows:
            cols += [k for k in r if k not in cols]
        ws.append(cols or ["(no rows)"])
        for c in ws[1]:
            c.font, c.fill = Font(bold=True, color="FFFFFF"), head
        for r in rows:
            ws.append([_cell(r.get(k)) for k in cols])
        for i, k in enumerate(cols, 1):
            ws.column_dimensions[get_column_letter(i)].width = min(48, max(9, len(k) + 2))
        ws.freeze_panes = "B2"

    day_rows, trade_rows, sig_rows, alert_rows, diff_rows = [], [], [], [], []
    for d in days:
        m = d["market"].get("NIFTY", {})
        book = d["summary"]["books"].get("PAPER", {})
        day_rows.append(
            {
                "date": d["date"],
                "weekday": d["weekday"],
                "nifty_open": m.get("open"),
                "nifty_close": m.get("close"),
                "nifty_range": m.get("range_pts"),
                "nifty_change_pct": m.get("change_pct"),
                "nifty_gap_pct": m.get("gap_pct"),
                "vix_close": d["market"].get("INDIAVIX", {}).get("close"),
                "paper_trades": book.get("trades", 0),
                "paper_wins": book.get("wins", 0),
                "paper_net": book.get("net", 0),
                "signals": len(d["signals"]),
                "signals_traded": sum(1 for s in d["signals"] if s["traded"]),
                "check_matched": (d["daily_check"] or {}).get("matched"),
                "check_compared": (d["daily_check"] or {}).get("compared"),
                "alerts": len(d["alerts"]),
            }
        )
        trade_rows += [
            {"date": d["date"], **{k: v for k, v in t.items() if k != "uid"}} for t in d["trades"]
        ]
        sig_rows += [
            {
                "date": d["date"],
                **{k: v for k, v in s.items() if k != "checklist"},
                "reasons": "; ".join(s["reasons"]),
            }
            for s in d["signals"]
        ]
        alert_rows += [{"date": d["date"], **a} for a in d["alerts"]]
        for x in (d["daily_check"] or {}).get("differences", []):
            diff_rows.append(
                {
                    "date": d["date"],
                    "strategy": x.get("strategy"),
                    "kind": x.get("kind"),
                    "category": x.get("category"),
                    "detail": x.get("detail"),
                }
            )
    sheet("Days", day_rows, first=True)
    sheet("Trades", trade_rows)
    sheet("Signals", sig_rows)
    sheet("Paper vs backtest", diff_rows)
    sheet("Alerts", alert_rows)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _cell(v: Any) -> Any:
    if isinstance(v, (dict, list)):
        return json.dumps(v, default=str)[:30000]
    if isinstance(v, Decimal):
        return float(v)
    return v


def system_context(cfg: Any) -> dict[str, Any]:
    """What an AI needs to know about the system: the strategies and the risk rules."""
    from app.research.lab.catalog import PAPER_PICKS

    r = cfg.risk
    return {
        "instrument": "NIFTY weekly options, bought only (calls for up, puts for down)",
        "levels": "stop and target are NIFTY index levels; square-off 15:10 IST; entries "
        "09:30-14:45",
        "entry_order": "limit at ask + buffer, re-priced each second up to 5 times, "
        "given up beyond 3% (D93)",
        "books": "PAPER = the shared portfolio (one position per slot, priority order); "
        "SHADOW:<strategy> = every signal of that strategy on its own",
        "strategies": {k: {"name": n, "rule": desc} for k, (n, desc) in PAPER_PICKS.items()},
        "risk": {
            "capital_inr": float(r.capital_inr),
            "strategy_capital_pct": float(r.strategy_capital_pct),
            "tradable_underlyings": list(r.tradable_underlyings),
        },
    }


def ai_pack(cfg: Any, days: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "format": PACK_FORMAT,
        "created": dt.datetime.now(IST).isoformat(timespec="seconds"),
        "instructions": AI_INSTRUCTIONS,
        "answer_schema": AI_SCHEMA,
        "system": system_context(cfg),
        "period": {"from": days[0]["date"], "to": days[-1]["date"]} if days else None,
        "days": days,
    }


def review_markdown(answer: dict[str, Any], period: str, provider: str) -> str:
    out = [
        f"# AI journal review {period}",
        "",
        f"_By {provider}. Advisory only._",
        "",
        "## Summary",
        "",
        str(answer.get("summary", "")),
        "",
        "## Strategies",
        "",
    ]
    out += [
        f"- **{s.get('strategy')}**: {s.get('verdict')} — {s.get('evidence')}"
        for s in answer.get("strategies", [])
    ]
    out += ["", "## Execution", "", str(answer.get("execution", "")), "", "## Possible bugs", ""]
    out += [f"- {b}" for b in answer.get("bugs", [])] or ["- none named"]
    out += ["", "## Suggested changes (test in the lab first)", ""]
    out += [f"{i}. {c}" for i, c in enumerate(answer.get("changes", []), 1)] or ["- none"]
    return "\n".join(out) + "\n"


async def run_ai_review(
    cfg: Any, db: Engine, a: dt.date, b: dt.date, alerts: Any = None, reports: Path = REPORTS
) -> dict[str, Any]:
    """Send the pack for [a, b] to the first configured AI provider; save the answer."""
    from app.ai.providers import make_provider
    from app.config.secrets import Secrets
    from app.core.scrub import redact

    days = [day_detail(db, d, reports) for d in trading_days(db, a, b)]
    if not days:
        return {"status": "no trading days in that period"}
    secrets = Secrets()
    prov = next(
        (
            p
            for p in (make_provider(cfg.ai.slot1, secrets), make_provider(cfg.ai.slot2, secrets))
            if p is not None
        ),
        None,
    )
    if prov is None:
        return {
            "status": "no AI provider configured (set an API key); download the AI pack "
            "instead and give it to any AI"
        }
    pack = ai_pack(cfg, days)
    user = redact(json.dumps({k: v for k, v in pack.items() if k != "instructions"}, default=str))
    text, _, _ = await prov.complete(AI_INSTRUCTIONS, user, AI_SCHEMA, 180.0, 4000)
    answer = json.loads(text)
    period = f"{a}_{b}"
    out = reports / "ai_review"
    out.mkdir(parents=True, exist_ok=True)
    md = review_markdown(answer, f"{a} .. {b}", prov.name)
    (out / f"{period}.md").write_text(md, encoding="utf-8")
    (out / f"{period}.json").write_text(json.dumps(answer, indent=1), encoding="utf-8")
    if alerts is not None:
        alerts.emit(
            "info",
            "AI",
            f"🤖 AI review {a:%d %b} - {b:%d %b} ({prov.name})\n"
            + str(answer.get("summary", ""))[:900]
            + f"\nFull review: reports/ai_review/{period}.md",
            {"period": period},
        )
    return {"status": "done", "file": f"reports/ai_review/{period}.md", "answer": answer}


def reviews(reports: Path = REPORTS) -> list[dict[str, Any]]:
    d = reports / "ai_review"
    if not d.exists():
        return []
    return [
        {"period": p.stem, "markdown": p.read_text(encoding="utf-8")}
        for p in sorted(d.glob("*.md"), reverse=True)[:12]
    ]
