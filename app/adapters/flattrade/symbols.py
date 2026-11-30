"""Flattrade scrip master -> instrument keys (brief section 14.3).

Public CSVs (docs "Scrip Master"), e.g.
https://flattrade.s3.ap-south-1.amazonaws.com/scripmaster/Nfo_Index_Derivatives.csv
Columns: Exchange,Token,Lotsize,Symbol,Tradingsymbol,Instrument,Expiry,Strike,Optiontype
(Expiry like 25-JAN-2027). There is no tick-size column: tick size is taken from the
data broker's master for the SAME key, and `cross_check` blocks trading when the two
masters disagree on a contract we might trade.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
from collections.abc import Iterable
from decimal import Decimal

from app.adapters.base import InstrumentInfo, InstrumentMappingError
from app.core.types import InstrumentKey, OptionType

MASTER_URLS = {
    "NFO_INDEX": "https://flattrade.s3.ap-south-1.amazonaws.com/scripmaster/"
    "Nfo_Index_Derivatives.csv",
    "NSE_EQ": "https://flattrade.s3.ap-south-1.amazonaws.com/scripmaster/NSE_Equity.csv",
}


_MONTHS = {
    m: i
    for i, m in enumerate(
        ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"), 1
    )
}


def _date(s: str) -> dt.date:
    """25-JAN-2027 -> date (no locale-dependent parsing)."""
    d, m, y = s.strip().split("-")
    return dt.date(int(y), _MONTHS[m.upper()], int(d))


def parse_nfo_master(text: str, tick: Decimal = Decimal("0.05")) -> list[InstrumentInfo]:
    out = []
    for r in csv.DictReader(io.StringIO(text)):
        try:
            exp = _date(r["Expiry"])
            lot = int(r["Lotsize"])
            ins = r["Instrument"].strip()
            if ins == "OPTIDX":
                key = InstrumentKey.option(
                    r["Symbol"].strip(),
                    exp,
                    r["Strike"].strip(),
                    OptionType(r["Optiontype"].strip()),
                )
            elif ins == "FUTIDX":
                key = InstrumentKey.future(r["Symbol"].strip(), exp)
            else:
                continue
        except (KeyError, ValueError):
            continue  # malformed row: never guessed
        out.append(
            InstrumentInfo(
                key=key,
                broker_symbol=r["Tradingsymbol"].strip(),
                broker_token=r["Token"].strip(),
                lot_size=lot,
                tick_size=tick,
            )
        )
    return out


class FlattradeSymbols:
    def __init__(self, infos: Iterable[InstrumentInfo]) -> None:
        self._by_key: dict[InstrumentKey, InstrumentInfo] = {}
        self._by_tsym: dict[str, InstrumentInfo] = {}
        for i in infos:
            self._by_key[i.key] = i
            self._by_tsym[i.broker_symbol] = i

    def __len__(self) -> int:
        return len(self._by_key)

    def info(self, key: InstrumentKey) -> InstrumentInfo:
        i = self._by_key.get(key)
        if i is None:
            raise InstrumentMappingError(f"{key.canonical} not in Flattrade's master")
        return i

    def key_for(self, tsym: str) -> InstrumentKey | None:
        i = self._by_tsym.get(tsym)
        return i.key if i else None

    def infos(self) -> list[InstrumentInfo]:
        return list(self._by_key.values())


def cross_check(
    data_side: object,
    exec_side: FlattradeSymbols,
    underlying: str,
    spot: float,
    expiries: list[dt.date],
    n_strikes: int = 10,
) -> list[str]:
    """Section 14.3: ATM +/- n strikes, CE and PE, for the given expiries must exist on
    both sides with the same lot size. Returns the problems (empty = ok)."""
    from app.adapters.fyers.symbols import SymbolMap

    assert isinstance(data_side, SymbolMap)
    problems: list[str] = []
    for exp in expiries:
        strikes = data_side.strikes(underlying, exp)
        if not strikes:
            problems.append(f"{underlying} {exp}: no strikes on the data side")
            continue
        atm = min(strikes, key=lambda k: abs(float(k) - spot))
        i = strikes.index(atm)
        for k in strikes[max(0, i - n_strikes) : i + n_strikes + 1]:
            for ot in (OptionType.CE, OptionType.PE):
                key = InstrumentKey.option(underlying, exp, k, ot)
                try:
                    d = data_side.info(key)
                except InstrumentMappingError:
                    continue  # listed on one side only at the data broker: not traded
                try:
                    e = exec_side.info(key)
                except InstrumentMappingError:
                    problems.append(f"{key.canonical}: missing at the execution broker")
                    continue
                if d.lot_size != e.lot_size:
                    problems.append(
                        f"{key.canonical}: lot {d.lot_size} (data) vs {e.lot_size} (execution)"
                    )
    return problems


def with_ticks(exec_side: FlattradeSymbols, data_side: object) -> FlattradeSymbols:
    """Copy tick sizes from the data broker's master (same key)."""
    from app.adapters.fyers.symbols import SymbolMap

    assert isinstance(data_side, SymbolMap)
    out = []
    for i in exec_side.infos():
        try:
            tick = data_side.info(i.key).tick_size
        except InstrumentMappingError:
            tick = i.tick_size
        out.append(i.model_copy(update={"tick_size": tick}))
    return FlattradeSymbols(out)
