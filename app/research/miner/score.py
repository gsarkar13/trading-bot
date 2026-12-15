"""Combined chain score (D142): trade only where several chain signals agree.

The option-chain signals predict NIFTY's direction (D141: on the index move they beat
luck, 197 setups vs at most 116), but one or two signals at a time are too weak per trade
to pay for an option's spread, charges and decay. This study adds them up:

1. Target: on every chain entry (ATM call and put every 15 minutes, as in D128), the NIFTY
   move in the trade's direction over the next 60 minutes (the 60-minute timed exit,
   stop active), in index points.
2. Weights, from the DISCOVERY period only: for each tag an entry can carry (the chain
   features' low/mid/high, time of day, VIX, day type), the average target of entries
   with that tag minus the average of all entries of that direction, shrunk towards zero
   when the tag is rare (n / (n + 300)).
3. Score of an entry = the sum of its tags' weights. Cut-offs: the discovery period's top
   5%, 10% and 20% of scores, per direction.
4. Each entry is tagged s_top5 / s_top10 / s_top20 (all that apply) and the usual search,
   real option prices, periods, Level A/B rules and day-shuffled luck check judge them.
   Validation and test never touch the weights or cut-offs.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from app.research.miner.data import MinerData, day_type
from app.research.miner.events import Event, TfPoint
from app.research.miner.exits import simulate

TOPS = (5, 10, 20)
TARGET = "time60"
SHRINK = 300.0
MODEL_VERSION = 1


def side(direction: int) -> str:
    return "CE" if direction > 0 else "PE"


def model_doc(
    weights: dict[tuple[int, str], float],
    cuts: dict[int, dict[int, float]],
    chain_cuts: dict[str, tuple[float, float]],
    discovery_end: dt.date,
) -> dict[str, Any]:
    """Everything the live strategies need to compute the same score (D144): every tag's
    weight per side, the score cut-offs and the chain features' tertile cuts. Fitted on the
    discovery period only, so any `mine --score` run writes the same model."""
    return {
        "kind": "chain_score",
        "version": MODEL_VERSION,
        "target": f"NIFTY points over {TARGET}",
        "discovery_end": discovery_end.isoformat(),
        "chain_cuts": {k: [v[0], v[1]] for k, v in sorted(chain_cuts.items())},
        "weights": {
            s: {t: w for (d, t), w in sorted(weights.items()) if side(d) == s} for s in ("CE", "PE")
        },
        "cuts": {side(d): {str(q): x for q, x in sorted(v.items())} for d, v in cuts.items()},
    }


def tags_of(e: Event) -> tuple[str, ...]:
    return (*e.locations, *e.context, day_type(e.dte))


def target(e: Event, data: MinerData, trail15: dict[int, list[TfPoint]]) -> float:
    """NIFTY points in the trade's direction over the next 60 minutes (stop active)."""
    o = simulate(e, data, trail15.get(e.day, []), TARGET)
    return sum(e.direction * (leg.price - e.entry) for leg in o.legs) / len(o.legs)


def fit(
    events: list[Event], ys: list[float], data: MinerData, discovery_end: dt.date
) -> tuple[dict[tuple[int, str], float], dict[int, dict[int, float]]]:
    """Tag weights and top-q score cut-offs per direction, from discovery entries only."""
    sums: dict[tuple[int, str], list[float]] = {}
    base: dict[int, list[float]] = {}
    disc = [(e, y) for e, y in zip(events, ys, strict=True) if data.days[e.day] <= discovery_end]
    for e, y in disc:
        b = base.setdefault(e.direction, [0.0, 0.0])
        b[0] += y
        b[1] += 1
        for t in tags_of(e):
            s = sums.setdefault((e.direction, t), [0.0, 0.0])
            s[0] += y
            s[1] += 1
    mean = {d: v[0] / v[1] for d, v in base.items() if v[1]}
    weights = {
        k: (v[0] / v[1] - mean[k[0]]) * v[1] / (v[1] + SHRINK)
        for k, v in sums.items()
        if v[1] and k[0] in mean
    }
    cuts: dict[int, dict[int, float]] = {}
    for d in mean:
        scores = sorted((score(e, weights) for e, _ in disc if e.direction == d), reverse=True)
        if scores:
            cuts[d] = {q: scores[max(0, len(scores) * q // 100 - 1)] for q in TOPS}
    return weights, cuts


def score(e: Event, weights: dict[tuple[int, str], float]) -> float:
    # sorted tag order, exactly as `chain_features.score_of` adds them live (D144)
    return sum(weights.get((e.direction, t), 0.0) for t in sorted(tags_of(e)))


def build_events(
    events: list[Event],
    data: MinerData,
    trail15: dict[int, list[TfPoint]],
    discovery_end: dt.date,
    chain_cuts: dict[str, tuple[float, float]] | None = None,
) -> tuple[list[Event], dict[str, Any]]:
    """The chain entries re-tagged by their combined score (s_topQ), plus what was fitted
    (info["model"]: the full model for the live strategies, see `model_doc`)."""
    ys = [target(e, data, trail15) for e in events]
    weights, cuts = fit(events, ys, data, discovery_end)
    out: list[Event] = []
    for e in events:
        sc = score(e, weights)
        c = cuts.get(e.direction, {})
        locs = tuple(f"s_top{q}" for q in TOPS if q in c and sc >= c[q])
        out.append(
            Event(
                len(out),
                e.tf,
                "score_CE" if e.direction > 0 else "score_PE",
                e.direction,
                e.day,
                e.signal,
                e.entry_idx,
                e.entry,
                e.stop,
                e.atr,
                locs,
                (),
                e.dte,
            )
        )
    top = sorted(weights.items(), key=lambda kv: -abs(kv[1]))[:20]
    info = {
        "target": f"NIFTY points over {TARGET}",
        "cuts": {side(d): v for d, v in cuts.items()},
        "strongest_weights": [
            {"side": side(d), "tag": t, "points": round(w, 2)} for (d, t), w in top
        ],
        "model": model_doc(weights, cuts, chain_cuts or {}, discovery_end),
    }
    return out, info
