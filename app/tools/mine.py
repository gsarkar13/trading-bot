# ruff: noqa: E501
"""Setup miner (D126): find chart setups that held up over the whole NIFTY history.

    algo-tool mine                          # whole history, all timeframes
    algo-tool mine --from 2021-11-17 --tfs 15,30

Heavy: run it on the laptop (research node), not on the trading server during market
hours. Writes reports/miner/miner_<from>_<to>_<stamp>.xlsx and a .json of the survivors.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
import time
from pathlib import Path

from app.core.timeutil import IST


def refused(role: str, on_server: bool, now: dt.datetime) -> str | None:
    """On the trading server: only with --on-server, and never 08:30-15:45 on a weekday
    (it needs a few GB of memory; the engine comes first)."""
    if role != "execution":
        return None
    if not on_server:
        return (
            "This needs a few GB of memory: run it on the laptop (research node). "
            "On the trading server only with --on-server, after 15:45."
        )
    if now.weekday() < 5 and dt.time(8, 30) <= now.time() <= dt.time(15, 45):
        return "Not on the trading server between 08:30 and 15:45 on a weekday: run it after 15:45."
    return None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="algo-tool mine", description=__doc__)
    ap.add_argument("--from", dest="a", type=dt.date.fromisoformat, default=dt.date(2021, 11, 17))
    ap.add_argument("--to", dest="b", type=dt.date.fromisoformat, default=None)
    ap.add_argument("--tfs", default="5,15,30,60", help="candle sizes in minutes")
    ap.add_argument("--max", type=int, default=50, help="survivors kept per lot size")
    ap.add_argument("--on-server", action="store_true", help="allow it on the trading server")
    ap.add_argument("--luck", type=int, default=3, help="luck-check runs on shuffled outcomes")
    studies = ap.add_mutually_exclusive_group()  # one study per run: no report mixes inputs
    studies.add_argument(
        "--chain", action="store_true", help="option-chain study (D128), not candles"
    )
    studies.add_argument("--vol", action="store_true", help="volatility-timing study (D135)")
    studies.add_argument("--momentum", action="store_true", help="intraday-momentum study (D136)")
    studies.add_argument("--breadth", action="store_true", help="breadth / lead-lag study (D138)")
    studies.add_argument("--score", action="store_true", help="combined chain score study (D142)")
    studies.add_argument(
        "--scalp", action="store_true", help="1-minute scalping study, 2-5 minute exits (D158)"
    )
    ap.add_argument(
        "--itm", type=int, default=0, help="strikes in the money (0 = ATM, negative = out)"
    )
    ap.add_argument(
        "--half-spread",
        type=float,
        default=None,
        help="option half-spread in points per side (default from config; measure it with "
        "algo-tool spread_check on the server)",
    )
    pricing = ap.add_mutually_exclusive_group()
    pricing.add_argument(
        "--no-costs", action="store_true", help="diagnostic: no spread, slippage or charges"
    )
    pricing.add_argument(
        "--index", action="store_true", help="diagnostic: score the NIFTY move itself, no option"
    )
    a = ap.parse_args(argv)
    if a.half_spread is not None and a.half_spread < 0:
        ap.error("--half-spread must be 0 or more")
    now = dt.datetime.now(IST)
    from app.config.loader import REPO_ROOT, load_config

    cfg = load_config()
    why = refused(cfg.instance.instance_role.value, a.on_server, now)
    if why:
        print(why)
        return 2
    b = a.b or now.date() - dt.timedelta(days=1)
    t0 = time.monotonic()
    from app.db.session import make_engine
    from app.research import day0_options as d0
    from app.research import dhan_options as dh
    from app.research.costs import ChargesTable
    from app.research.miner import data as md
    from app.research.miner import evaluate as ev_mod
    from app.research.miner import report
    from app.research.miner.events import Found, find_events
    from app.research.miner.exits import VARIANTS, simulate
    from app.research.miner.pricing import Pricer

    eng = make_engine(cfg.database.url, cfg.database.sqlite_busy_timeout_ms)
    print(
        f"Loading NIFTY {a.a} .. {b} and the option volume (first run: a few minutes) ...",
        flush=True,
    )
    data = md.load(eng, a.a, b)
    print(f"  {len(data.days)} days, {len(data.m):,} minutes", flush=True)
    tfs = tuple(int(x) for x in a.tfs.split(","))
    straddle = ""
    score_info: dict[str, object] = {}
    score_model: object = None
    if a.chain or a.vol or a.score:
        from app.research.miner import chain

        tfs = (15,)
        found = find_events(data, tfs)  # for the 15-minute ATR and trailing points only
        print("Reading the option chain (OI, IV, prices) at every slot ...", flush=True)
        # Day0: next week's chain from the Day0 store; expiry days without it are skipped
        snaps = chain.load_snaps(dh.DB_PATH, data, d0.DB_PATH)
        if a.vol:
            from app.research.miner import vol

            straddle = vol.STRADDLE
            events, cuts = vol.build_events(data, snaps, found.trail[15], ev_mod.DISCOVERY_END)
        else:
            events, cuts = chain.build_events(data, snaps, found.trail[15], ev_mod.DISCOVERY_END)
        if a.score:
            from app.research.miner import score

            print("Fitting the combined score on the discovery period ...", flush=True)
            events, score_info = score.build_events(
                events, data, found.trail[15], ev_mod.DISCOVERY_END, cuts
            )
            score_model = score_info.pop("model")
        print(f"Chain entries (ATM call and put every 15 minutes): {len(events):,}", flush=True)
    elif a.breadth:
        from app.research import stocks as st
        from app.research.miner import breadth

        tfs = (5,)
        found = find_events(data, tfs)  # 5-minute ATR and trailing points
        print("Lining up the 50 NIFTY stocks' minutes ...", flush=True)
        px = st.aligned(data.m.ts)
        if not px:
            print("No stock minutes: run python -m app.tools.stocks_import first.")
            return 2
        events, cuts = breadth.build_events(data, px, found.trail[5], ev_mod.DISCOVERY_END)
        print(f"Breadth entries (call and put every 5 minutes): {len(events):,}", flush=True)
    elif a.scalp:
        from app.research.miner import scalp

        tfs = (1,)
        found = Found([], {})  # no trailing points: scalp exits are their own
        events, cuts = scalp.build_events(data, ev_mod.DISCOVERY_END)
        ev_mod.use_variants(scalp.VARIANTS)
        print(f"Scalp entries (1-minute setups, calls and puts): {len(events):,}", flush=True)
    elif a.momentum:
        from app.research.miner import momentum

        tfs = (15,)
        found = find_events(data, tfs)  # for the 15-minute ATR and trailing points only
        events, cuts = momentum.build_events(data, found.trail[15], ev_mod.DISCOVERY_END)
        print(f"Momentum entries (call and put every 15 minutes): {len(events):,}", flush=True)
    else:
        cuts = {}
        found = find_events(data, tfs)
        events = found.events
        print(f"Formations and level breaks found: {len(events):,}", flush=True)
    store = dh.open_store() if dh.trusted() else None
    if store is None:
        print("  option history not trusted / missing: rupees cannot be computed")
    day0 = d0.open_day0() if store is not None else None
    held = d0.stored_days()
    n_exp = sum(1 for i, d in enumerate(data.days) if data.expiry[i] == d)
    n_held = sum(
        1 for i, d in enumerate(data.days) if data.expiry[i] == d and d.isoformat() in held
    )
    print(
        f"  Day0 (expiry days): real next-week candles on {n_held} of {n_exp}; the rest are not "
        "traded" + ("" if held else " (run: python -m app.tools.day0_import)"),
        flush=True,
    )
    rc = cfg.research
    half = rc.costs["NIFTY"].half_spread_points if a.half_spread is None else a.half_spread
    extra = half + rc.slippage_ticks_per_side * rc.option_tick
    pricer = Pricer(
        data,
        store,
        ChargesTable(REPO_ROOT / "config" / "charges.yaml"),
        extra,
        rc.execution_broker,
        day0,
        a.itm,
        "index" if a.index else "nocost" if a.no_costs else "option",
    )
    if a.index or a.no_costs:
        print(
            "  DIAGNOSTIC: "
            + (
                "NIFTY points x 65, no option, no costs"
                if a.index
                else "real option prices, no spread/slippage/charges"
            )
            + " - not a tradable result",
            flush=True,
        )
    if a.itm:
        print(f"  strikes: {a.itm} in the money (negative = out of the money)", flush=True)
    results: list[ev_mod.Result] = []
    gaps: dict[int, list[float]] = {}  # direction -> formula minus real, Day0 trades
    priced = day0_priced = 0
    for n, e in enumerate(sorted(events, key=lambda x: x.entry_idx)):
        pts = found.trail.get(e.tf, {}).get(e.day, [])
        row: list[tuple[float | None, float]] = []
        exits: list[int] = []
        if e.pattern == straddle:  # call + put, time exits only: per straddle (1 lot each)
            legs = [(x, pricer.bars(x)) for x in vol.straddle_legs(e)]
            for v in VARIANTS:
                if not v.startswith("time"):
                    row.append((None, 0.0))
                    exits.append(e.entry_idx)
                    continue
                outs = [(x, simulate(x, data, pts, v), b) for x, b in legs]
                got = [pricer.rupees(x, o, b) for x, o, b in outs]
                ok = all(g is not None for g in got)
                row.append((float(sum(g for g in got if g is not None)) if ok else None, 0.0))
                exits.append(max(o.legs[-1].idx for _, o, _ in outs))
            has = any(r is not None for r, _ in row) and pricer.mode != "index"
            priced += has
            day0_priced += has and pricer.is_day0(e)
            results.append(ev_mod.Result(e, row, exits))
            continue
        bars = pricer.bars(e)
        for v in ev_mod.VARIANTS:
            o = scalp.simulate(e, data, v) if a.scalp else simulate(e, data, pts, v)
            rs = pricer.rupees(e, o, bars)
            row.append((rs, o.r))
            exits.append(o.legs[-1].idx)
            gap = pricer.formula_gap(e, o, rs)
            if gap is not None:
                gaps.setdefault(e.direction, []).append(gap)
        has = any(r is not None for r, _ in row) and pricer.mode != "index"
        priced += has
        day0_priced += has and pricer.is_day0(e)
        results.append(ev_mod.Result(e, row, exits))
        if n and n % 20000 == 0:
            print(f"  exits simulated for {n:,} events", flush=True)
    print(f"  priced with real option candles: {priced:,} of {len(results):,}", flush=True)
    allg = [g for v in gaps.values() for g in v]

    def avg(v: list[float]) -> float | None:
        return round(sum(v) / len(v), 1) if v else None

    day0_formula = {
        "trades": len(allg),
        "avg_rs_per_trade": avg(allg),
        "calls": avg(gaps.get(1, [])),
        "puts": avg(gaps.get(-1, [])),
    }
    if allg:
        print(
            f"  Day0 formula check on real expiry-day prices: the old formula was off by Rs "
            f"{day0_formula['avg_rs_per_trade']}/trade (calls {day0_formula['calls']}, "
            f"puts {day0_formula['puts']}; + = too optimistic); not used any more",
            flush=True,
        )
    print("Scoring every setup x exit (discovery -> validation -> test) ...", flush=True)
    real_t = ev_mod.evaluate(data, results, light=True)["t_values"]
    rows: list[dict[str, object]] = []
    min_t: float | None = 0.0
    if a.luck > 0:
        print(
            f"Luck check: the same search on day-shuffled outcomes, {a.luck} times ...", flush=True
        )
        rows, min_t = ev_mod.strictness(real_t, ev_mod.luck_check(data, results, a.luck))
    # only setups above the bar where the real search clearly beats chance (none if no bar does)
    ev = ev_mod.evaluate(data, results, max_out=a.max, min_t=min_t if min_t is not None else 1e9)
    surv = ev["survivors"]
    combined = {
        "1_lot": ev_mod.portfolio([s for s in surv if s.lots == 1], results, data),
        "2_lots": ev_mod.portfolio([s for s in surv if s.lots == 2], results, data),
    }
    kind = (
        "scalp"
        if a.scalp
        else "score"
        if a.score
        else "vol"
        if a.vol
        else "chain"
        if a.chain
        else "momentum"
        if a.momentum
        else "breadth"
        if a.breadth
        else "miner"
    )
    study = {
        "vol": "volatility timing",
        "chain": "option chain",
        "momentum": "intraday momentum",
        "breadth": "breadth and heavyweight lead-lag",
        "score": "combined chain score",
        "scalp": "1-minute scalping, 2-5 minute exits",
        "miner": "candles at levels",
    }[kind]
    summary = {
        "study": study,
        "strikes_in_the_money": a.itm,
        "pricing": "index" if a.index else "nocost" if a.no_costs else "option",
        "half_spread": half,
        "slippage_per_side": rc.slippage_ticks_per_side * rc.option_tick,
        "from": str(a.a),
        "period": f"{data.days[0]} .. {data.days[-1]}",
        "trading_days": len(data.days),
        "timeframes": list(tfs),
        "events": len(results),
        "priced_with_real_options": priced,
        "day0_expiry_days": n_exp,
        "day0_days_with_real_data": n_held,
        "day0_events_priced": day0_priced,
        "day0_formula_vs_real": day0_formula,
        "periods": {
            "discovery": f"{data.days[0]} .. {ev_mod.DISCOVERY_END}",
            "validation": f"{ev_mod.DISCOVERY_END + dt.timedelta(days=1)} .. {ev_mod.VALIDATION_END}",
            "test": f"{ev_mod.VALIDATION_END + dt.timedelta(days=1)} .. {data.days[-1]}",
        },
        "tested": ev["tested"],
        "confirmed_in_validation": ev["confirmed_in_validation"],
        "level_a_or_b": ev["level_a_or_b"],
        "kept_1_lot": sum(1 for s in surv if s.lots == 1),
        "kept_2_lots": sum(1 for s in surv if s.lots == 2),
        "level_b": sum(1 for s in surv if s.level == "B"),
        "luck_check": rows,
        "min_t_used": min_t,
        "combined": combined,
        "chain_cuts": {k: [v[0], v[1]] for k, v in cuts.items()},  # full precision
        "score": score_info,
        "exits_explained": (
            "slS = stop S NIFTY points; tpKx = target K x the stop; _Nm = out after N "
            "minutes; timeNm = no target. Stop checked first inside a minute."
            if a.scalp
            else ""
        ),
        "elapsed_s": round(time.monotonic() - t0),
    }
    stamp = now.strftime("%Y%m%d_%H%M")
    out = Path("reports") / "miner"
    diag = "_index" if a.index else "_nocost" if a.no_costs else ""
    hs = "" if a.half_spread is None else f"_hs{a.half_spread:g}"
    name = (
        f"{kind}{f'_itm{a.itm}' if a.itm else ''}{diag}{hs}_{data.days[0]}_{data.days[-1]}_{stamp}"
    )
    xlsx = report.write(out / f"{name}.xlsx", summary, ev)
    js = out / f"{name}.json"
    js.write_text(
        json.dumps({"summary": summary, "survivors": report.specs(ev)}, indent=1), encoding="utf-8"
    )
    print(json.dumps(summary, indent=1))
    if rows:
        print("\nLuck check (Level A/B setups at each t-statistic bar; real vs day-shuffled):")
        for r in rows:
            print(
                f"  t >= {r['min_t']:<4}  real {r['real']:>4}   luck {r['luck']} "
                f"(avg {r['luck_avg']})  {'<- beats luck' if r['beats_luck'] else ''}"
            )
        print(
            f"Kept: setups with t >= {min_t}."
            if min_t is not None
            else "No bar beats luck: nothing is kept. The setups found are chance."
        )
    print("\nTop setups (1 lot, full trailing run):")
    for s in [x for x in surv if x.lots == 1][:10]:
        r = s.row()
        print(
            f"  {s.level} {s.key} / {s.variant}: {r['all_trades']} trades, "
            f"Rs {r['all_per_trade']}/trade, win {r['all_win_rate']:.0%}, PF {r['all_profit_factor']}, "
            f"test Rs {r['test_per_trade']}, days: {r['good_day_types']}"
        )
    print("\nTop setups (2 lots, half booked, rest trailed):")
    for s in [x for x in surv if x.lots == 2][:10]:
        r = s.row()
        print(
            f"  {s.level} {s.key} / {s.variant}: {r['all_trades']} trades, "
            f"Rs {r['all_per_trade']}/lot/trade, win {r['all_win_rate']:.0%}, PF {r['all_profit_factor']}, "
            f"test Rs {r['test_per_trade']}, days: {r['good_day_types']}"
        )
    print(f"\nSpreadsheet: {xlsx}\nSurvivors:   {js}")
    if score_model is not None:
        # the live chain-score strategies' model (D144); the same for every --score run
        mp = out / "score_model.json"
        mp.write_text(json.dumps(score_model, indent=1), encoding="utf-8")
        print(f"Score model: {mp}  (for the paper strategies: attach it in the chat)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
