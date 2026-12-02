"""Option chain for the dashboard (plan item E): a Fyers option-chain response (with
greeks) turned into rows by strike plus the usual summary numbers. Pure and read-only.

Fyers sends per strike and side: ltp, ltpch, ltpchp, bid, ask, volume, oi, oich, oichp,
prev_oi, and with greeks=1 `greeks.{delta, gamma, theta, vega, iv}` (iv in percent).
The first element of optionsChain is the underlying (strike_price -1, `ltp`, `fp` =
futures price). Totals `callOi` / `putOi` come with the response (BROKER_NOTES.md).
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from typing import Any

from app.core.timeutil import IST

LEG_FIELDS = ("ltp", "ltpch", "ltpchp", "bid", "ask", "volume", "oi", "oich", "oichp")
GREEKS = ("iv", "delta", "gamma", "theta", "vega")


def _f(v: Any) -> float | None:
    try:
        return None if v is None or v == "" else float(v)
    except (TypeError, ValueError):
        return None


def max_pain(strikes: list[float], ce_oi: dict[float, float], pe_oi: dict[float, float]) -> float:
    """The expiry price at which option buyers' total intrinsic value is smallest."""

    def pain(k: float) -> float:
        return sum(
            ce_oi.get(s, 0) * max(0.0, k - s) + pe_oi.get(s, 0) * max(0.0, s - k) for s in strikes
        )

    return min(strikes, key=pain)


def chain_view(
    resp: dict[str, Any], key_for: Callable[[str], str | None] = lambda s: None
) -> dict[str, Any]:
    data = resp.get("data", resp)
    spot = fut = None
    legs: dict[float, dict[str, Any]] = {}
    for r in data.get("optionsChain") or []:
        k = _f(r.get("strike_price"))
        if k is None or k < 0:
            spot, fut = _f(r.get("ltp")), _f(r.get("fp"))
            continue
        side = str(r.get("option_type", ""))
        if side not in ("CE", "PE"):
            continue
        g = r.get("greeks") or {}
        leg: dict[str, Any] = {f: _f(r.get(f)) for f in LEG_FIELDS}
        leg.update({f: _f(g.get(f, r.get(f))) for f in GREEKS})
        leg["symbol"] = r.get("symbol")
        leg["key"] = key_for(str(r.get("symbol", "")))
        legs.setdefault(k, {"strike": k, "CE": None, "PE": None})[side] = leg
    strikes = sorted(legs)
    rows = [legs[k] for k in strikes]

    def col(side: str, f: str) -> dict[float, float]:
        return {k: legs[k][side][f] or 0.0 for k in strikes if legs[k][side] is not None}

    ce_oi, pe_oi = col("CE", "oi"), col("PE", "oi")
    ce_vol, pe_vol = col("CE", "volume"), col("PE", "volume")
    call_oi = _f(data.get("callOi")) or sum(ce_oi.values())
    put_oi = _f(data.get("putOi")) or sum(pe_oi.values())
    atm = min(strikes, key=lambda k: abs(k - spot)) if strikes and spot is not None else None
    vix = data.get("indiavixData") or {}
    return {
        "spot": spot,
        "future": fut,
        "vix": _f(vix.get("ltp")),
        "atm": atm,
        "expiries": [
            {
                "date": dt.datetime.fromtimestamp(int(e["expiry"]), IST).date().isoformat(),
                "epoch": int(e["expiry"]),
            }
            for e in data.get("expiryData") or []
            if e.get("expiry")
        ],
        "summary": {
            # totals over the whole expiry as Fyers reports them
            "call_oi": call_oi,
            "put_oi": put_oi,
            "pcr_oi": round(put_oi / call_oi, 2) if call_oi else None,
            # the rest over the strikes shown
            "pcr_volume": round(sum(pe_vol.values()) / sum(ce_vol.values()), 2)
            if sum(ce_vol.values())
            else None,
            "ce_oi_change": sum(col("CE", "oich").values()),
            "pe_oi_change": sum(col("PE", "oich").values()),
            "max_pain": max_pain(strikes, ce_oi, pe_oi) if strikes else None,
            "max_ce_oi_strike": max(ce_oi, key=lambda k: ce_oi[k]) if ce_oi else None,
            "max_pe_oi_strike": max(pe_oi, key=lambda k: pe_oi[k]) if pe_oi else None,
        },
        "rows": rows,
    }
