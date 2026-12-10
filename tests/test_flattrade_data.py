"""Flattrade as the market-data broker (D102), against the docs' message shapes (no network)."""

from __future__ import annotations

import datetime as dt
import json
import time
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import unquote

import httpx2 as httpx
import pytest

from app.adapters.base import AuthExpiredError
from app.adapters.flattrade.data import (
    INDEX_TOKENS,
    FeedMap,
    FlattradeData,
    FlattradeTickStream,
    QuoteCache,
    daily_from_minutes,
    implied_vol,
    parse_feed,
    parse_tpseries,
)
from app.adapters.flattrade.symbols import FlattradeSymbols, parse_nfo_master, with_ticks
from app.adapters.fyers.chain import parse_chain
from app.adapters.fyers.symbols import SymbolMap, parse_master
from app.api.chain_view import chain_view
from app.config.loader import load_config
from app.core.ratelimit import RateLimiter
from app.core.timeutil import IST
from app.core.types import InstrumentKey, OptionType
from app.research.options import bs_price

FIX = Path(__file__).parent / "fixtures"
NOW = dt.datetime(2026, 11, 30, 5, 0, tzinfo=dt.UTC)  # 10:30 IST, Monday
FT = int(NOW.timestamp()) - 5  # a feed time just before "now"
CE = InstrumentKey.option("NIFTY", dt.date(2026, 12, 1), 24000, OptionType.CE)


def smap() -> SymbolMap:
    fo = (FIX / "fyers" / "NSE_FO_sample.csv").read_text()
    cm = (FIX / "fyers" / "NSE_CM_sample.csv").read_text()
    return SymbolMap(parse_master(fo + cm))


def fmap() -> FeedMap:
    s = smap()
    ft = parse_nfo_master((FIX / "flattrade" / "Nfo_Index_Derivatives_sample.csv").read_text())
    return FeedMap(s, with_ticks(FlattradeSymbols(ft), s))


def test_index_tokens_agree_with_the_exchange_codes_in_fyers_master() -> None:
    m = fmap()
    for u, sym in (
        ("NIFTY", "NSE:NIFTY50-INDEX"),
        ("BANKNIFTY", "NSE:NIFTYBANK-INDEX"),
        ("INDIAVIX", "NSE:INDIAVIX-INDEX"),
    ):
        assert m.for_symbol(sym) == ("NSE", INDEX_TOKENS[u])
        assert m.key("NSE", INDEX_TOKENS[u]) == InstrumentKey.index(u)
    exch, tok = m.scrip(CE)
    assert exch == "NFO" and m.key(exch, tok) == CE


# ------------------------------------------------------------------ history
def test_tpseries_rows_become_minute_bars_oldest_first() -> None:
    rows = [  # newest first, as the docs' sample; a zero filler row is dropped
        {
            "stat": "Ok",
            "time": "30-11-2026 09:16:00",
            "into": "0.00",
            "inth": "0.00",
            "intl": "0.00",
            "intc": "0.00",
            "intv": "0",
        },
        {
            "stat": "Ok",
            "time": "30-11-2026 09:15:00",
            "into": "24000",
            "inth": "24010",
            "intl": "23990",
            "intc": "24005",
            "intv": "120",
            "oi": "5000",
        },
        {
            "stat": "Ok",
            "ssboe": str(int(dt.datetime(2026, 11, 30, 3, 47, tzinfo=dt.UTC).timestamp())),
            "time": "x",
            "into": "24005",
            "inth": "24020",
            "intl": "24001",
            "intc": "24018",
            "intv": "80",
        },
    ]
    bars = parse_tpseries(rows)
    assert [b.ts for b in bars] == [
        dt.datetime(2026, 11, 30, 3, 45, tzinfo=dt.UTC),
        dt.datetime(2026, 11, 30, 3, 47, tzinfo=dt.UTC),
    ]
    assert bars[0].close == 24005 and bars[0].volume == 120 and bars[0].oi == 5000
    day = daily_from_minutes(bars, dt.date(2026, 11, 30))[0]
    assert (day.open, day.high, day.low, day.close, day.volume) == (24000, 24020, 23990, 24018, 200)
    assert day.ts == dt.datetime(2026, 11, 30, tzinfo=dt.UTC)
    assert parse_tpseries({"stat": "Not_Ok"}) == []


class FakePi:
    def __init__(self, reply: Any) -> None:
        self.reply = reply
        self.calls: list[tuple[str, dict[str, Any], str]] = []

    def handler(self, req: httpx.Request) -> httpx.Response:
        body = unquote(req.content.decode())
        jdata, _, jkey = body.removeprefix("jData=").partition("&jKey=")
        self.calls.append((req.url.path.rsplit("/", 1)[-1], json.loads(jdata), jkey))
        r = self.reply(self.calls[-1]) if callable(self.reply) else self.reply
        return httpx.Response(200, json=r)


def client(pi: FakePi, cache: QuoteCache | None = None) -> FlattradeData:
    return FlattradeData(
        "FT01",
        "SESSION",
        fmap(),
        cache or QuoteCache(),
        RateLimiter(100, 1000),
        http=httpx.Client(transport=httpx.MockTransport(pi.handler)),
        now=lambda: NOW,
    )


def test_history_asks_tpseries_for_the_session_and_maps_the_symbol() -> None:
    pi = FakePi(
        [
            {
                "stat": "Ok",
                "time": "30-11-2026 09:15:00",
                "into": "1",
                "inth": "2",
                "intl": "1",
                "intc": "2",
                "intv": "3",
            }
        ]
    )
    c = client(pi)
    bars = c.history("NSE:NIFTY50-INDEX", "1", dt.date(2026, 11, 30), dt.date(2026, 11, 30))
    ep, data, key = pi.calls[0]
    assert ep == "TPSeries" and key == "SESSION"
    assert data["exch"] == "NSE" and data["token"] == "26000" and data["intrv"] == "1"
    st = dt.datetime.fromtimestamp(int(data["st"]), IST)
    et = dt.datetime.fromtimestamp(int(data["et"]), IST)
    assert (st.hour, st.minute, et.hour, et.minute) == (9, 0, 15, 45)
    assert len(bars) == 1
    daily = c.history("NSE:NIFTY50-INDEX", "D", dt.date(2026, 11, 30), dt.date(2026, 11, 30))
    assert len(daily) == 1 and daily[0].ts.hour == 0


def test_expired_session_raises_auth_expired_and_no_data_is_empty() -> None:
    c = client(FakePi({"stat": "Not_Ok", "emsg": "Session Expired : Invalid Session Key"}))
    with pytest.raises(AuthExpiredError):
        c.history("NSE:NIFTY50-INDEX", "1", dt.date(2026, 11, 30), dt.date(2026, 11, 30))
    c = client(FakePi({"stat": "Not_Ok", "emsg": 'Error Occurred : 5 "no data"'}))
    assert c.history("NSE:NIFTY50-INDEX", "1", dt.date(2026, 11, 30), dt.date(2026, 11, 30)) == []


def test_quotes_use_the_live_cache_then_one_rest_call() -> None:
    pi = FakePi({"stat": "Ok", "lp": "101.5", "bp1": "101.0", "sp1": "102.0"})
    cache = QuoteCache()
    c = client(pi, cache)
    sym = smap().symbol(CE)
    q = c.quotes([sym])["d"][0]
    assert q["n"] == sym and q["v"] == {"bid": 101.0, "ask": 102.0, "lp": 101.5}
    assert [x[0] for x in pi.calls] == ["GetQuotes"]
    cache.update(*c.fmap.scrip(CE), {"lp": "99", "bp1": "98.9", "sp1": "99.1"})
    assert c.quotes([sym])["d"][0]["v"]["ask"] == 99.1 and len(pi.calls) == 1


# ------------------------------------------------------------------ live feed
def test_feed_merges_partial_updates_and_uses_the_exchange_time() -> None:
    m, cache = fmap(), QuoteCache()
    exch, tok = m.scrip(CE)
    ack = {
        "t": "tk",
        "e": exch,
        "tk": tok,
        "lp": "120.05",
        "bp1": "120.00",
        "sp1": "120.10",
        "bq1": "650",
        "sq1": "325",
        "v": "1000",
        "oi": "5000",
        "poi": "4000",
        "ft": str(FT),
    }
    t = parse_feed(ack, m, cache, NOW)
    assert t is not None and t.key == CE and float(t.ltp) == 120.05
    assert t.exchange_ts == dt.datetime.fromtimestamp(FT, dt.UTC)
    assert (t.bid_qty, t.ask_qty, t.cum_volume, t.oi) == (650, 325, 1000, 5000)
    # an update carries only what changed: the rest comes from the cache
    t2 = parse_feed(
        {"t": "tf", "e": exch, "tk": tok, "sp1": "120.20", "ft": str(FT + 1)}, m, cache, NOW
    )
    assert t2 is not None and float(t2.ask or 0) == 120.20 and float(t2.ltp) == 120.05
    # an OI-only change is cached but gives no tick; unknown scrips and acks are ignored
    assert parse_feed({"t": "tf", "e": exch, "tk": tok, "oi": "5100"}, m, cache, NOW) is None
    assert cache.get(exch, tok)["oi"] == "5100"  # type: ignore[index]
    assert parse_feed({"t": "tf", "e": "NFO", "tk": "999999", "lp": "1"}, m, cache, NOW) is None
    assert parse_feed({"t": "hk"}, m, cache, NOW) is None


def test_feed_without_a_feed_time_gives_no_tick() -> None:
    m, cache = fmap(), QuoteCache()
    msg = {"t": "tk", "e": "NSE", "tk": "26000", "lp": "24000.5"}
    assert parse_feed(msg, m, cache, NOW) is None  # fail closed: no exchange time


class FakeApp:
    """Stands in for websocket.WebSocketApp: records what was sent."""

    made: ClassVar[list[FakeApp]] = []

    def __init__(self, url: str, **cb: Any) -> None:
        self.url, self.cb, self.sent = url, cb, []
        FakeApp.made.append(self)

    def send(self, s: str) -> None:
        self.sent.append(json.loads(s))

    def close(self) -> None:
        pass

    def run_forever(self) -> None:
        pass


def test_stream_logs_in_then_subscribes_and_resubscribes_after_reconnect() -> None:
    FakeApp.made = []
    ticks: list[Any] = []
    status: list[str] = []
    m = fmap()
    s = FlattradeTickStream(
        "FT01",
        "SESSION",
        m,
        QuoteCache(),
        ticks.append,
        lambda k, _m: status.append(k),
        app_factory=FakeApp,
    )
    s.subscribe(["NSE:NIFTY50-INDEX"])  # before connect: remembered
    s._ws = FakeApp(s.url)
    s._opened(s._ws)
    assert s._ws.sent[0] == {
        "t": "a",
        "uid": "FT01",
        "actid": "FT01",
        "source": "API",
        "accesstoken": "SESSION",
    }
    s._message(s._ws, json.dumps({"t": "ak", "s": "OK"}))
    assert s._ws.sent[-1] == {"t": "t", "k": "NSE|26000"} and "connect" in status
    s.subscribe([smap().symbol(CE), "NSE:NIFTY50-INDEX"])
    assert s._ws.sent[-1] == {"t": "t", "k": f"NFO|{m.scrip(CE)[1]}"}
    s._message(
        s._ws,
        json.dumps(
            {"t": "tk", "e": "NSE", "tk": "26000", "lp": "24000", "ft": str(int(time.time()))}
        ),
    )
    assert ticks and ticks[0].key == InstrumentKey.index("NIFTY")
    # a new connection gets every scrip again
    s._ws = FakeApp(s.url)
    s._opened(s._ws)
    s._message(s._ws, json.dumps({"t": "ak", "s": "OK"}))
    assert s._ws.sent[-1]["k"].split("#") == ["NSE|26000", f"NFO|{m.scrip(CE)[1]}"]
    # a refused feed login is counted (the run loop stops after three)
    s._message(s._ws, json.dumps({"t": "ak", "s": "Not_Ok"}))
    assert s.auth_failures == 1


# ------------------------------------------------------------------ option chain
def test_option_chain_from_the_live_feed_reads_like_fyers() -> None:
    m, cache = fmap(), QuoteCache()
    pi = FakePi({"stat": "Ok"})
    c = client(pi, cache)
    subscribed: list[str] = []
    c.wait_for_feed_s = 0
    s = smap()
    cache.update("NSE", "26000", {"lp": "24010"})
    cache.update("NSE", "26017", {"lp": "13.2"})

    def sub(syms: Any) -> None:  # the feed answers each new contract with an ack
        subscribed.extend(syms)
        for sym in syms:
            k = s.key_for(sym)
            lp = 60.0 if k.option_type is OptionType.CE else 55.0
            cache.update(
                *m.scrip(k),
                {
                    "lp": str(lp),
                    "bp1": str(lp - 0.5),
                    "sp1": str(lp + 0.5),
                    "oi": "1000",
                    "poi": "900",
                    "v": "50",
                },
            )

    c.subscribe = sub
    resp = c.option_chain("NSE:NIFTY50-INDEX", 2, None, greeks=True)
    assert len(subscribed) == 10  # 5 strikes x CE/PE around 24000
    snap = parse_chain(resp, "NIFTY", s, NOW)
    assert snap.expiry == dt.date(2026, 12, 1) and float(snap.spot or 0) == 24010
    assert float(snap.india_vix or 0) == 13.2 and len(snap.rows) == 10
    row = next(r for r in snap.rows if r.key == CE)
    assert row.oi == 1000 and row.oi_change == 100 and float(row.ask or 0) == 60.5
    assert row.iv is not None and row.delta is not None and 0 < float(row.delta) < 1
    view = chain_view(resp)
    assert view["spot"] == 24010 and view["atm"] == 24000
    assert pi.calls == []  # everything came from the feed


def test_implied_vol_round_trip() -> None:
    p = bs_price(24000, 24100, 5 / 365, 0.14, 0.065, True)
    iv = implied_vol(p, 24000, 24100, 5 / 365, True)
    assert iv is not None and abs(iv - 0.14) < 1e-4
    assert implied_vol(0.0, 24000, 24100, 0.01, True) is None


# ------------------------------------------------------------------ choosing the broker
class Vault:
    def __init__(self, d: dict[str, str]) -> None:
        self.d = d

    def get(self, k: str) -> str | None:
        return self.d.get(k)


def test_data_feed_prefers_flattrade_and_falls_back_to_fyers(monkeypatch: Any) -> None:
    from app.adapters.flattrade.auth import VAULT_KEY, FlattradeToken
    from app.services import data_feed

    cfg = load_config()
    assert cfg.routing.live_ticks[0] == "flattrade"
    master = (FIX / "flattrade" / "Nfo_Index_Derivatives_sample.csv").read_text()
    monkeypatch.setattr(FlattradeData, "index_tokens", lambda self: dict(INDEX_TOKENS))
    hour = dt.timedelta(hours=1)
    tok = FlattradeToken("SESSION", "FT01", NOW - 3 * hour, NOW + 18 * hour)
    feed = data_feed.open_data_feed(
        cfg, Vault({VAULT_KEY: tok.to_json()}), smap(), lambda: NOW, download=lambda u: master
    )
    assert feed.name == "flattrade" and feed.hist_source == "flattrade_hist"
    assert feed.ws_source == "flattrade_ws" and feed.expires_at == tok.expires_at
    stream = feed.stream_factory(lambda t: None, lambda k, m: None)
    assert feed.client.subscribe == stream.subscribe

    # no Flattrade login: Fyers if it has one, else a clear error naming both
    with pytest.raises(data_feed.NoDataLogin, match="flattrade: no Flattrade login today"):
        data_feed.open_data_feed(cfg, Vault({}), smap(), lambda: NOW, download=lambda u: master)
    sentinel = object()
    monkeypatch.setattr(data_feed, "_fyers_token", lambda v, now: sentinel)
    monkeypatch.setattr(
        data_feed,
        "_fyers",
        lambda cfg, s, t: data_feed.DataFeed(
            "fyers", t, lambda a, b: None, NOW, "fyers_hist", "fyers_ws"
        ),
    )
    feed = data_feed.open_data_feed(cfg, Vault({}), smap(), lambda: NOW)
    assert feed.name == "fyers" and feed.skipped and feed.fyers_token is sentinel


def test_recorder_files_candles_under_the_day_brokers_source(migrated_engine: Any) -> None:
    from app.data.bars import Bar
    from app.data.store import load_bars
    from app.research.dataset import SOURCES
    from app.services.recorder import Recorder

    db = migrated_engine
    rec = Recorder(
        db,
        None,
        smap(),
        lambda a, b: None,  # type: ignore[arg-type]
        day=dt.date(2026, 11, 30),
        underlyings=("NIFTY",),
        chain_interval_s=30,
        n_strikes=2,
        start=NOW,
        stop=NOW,
        db_path=None,
        hist_source="flattrade_hist",
        ws_source="flattrade_ws",
    )
    b = Bar(dt.datetime(2026, 11, 30, 3, 45, tzinfo=dt.UTC), 1, 2, 1, 2, 5, None)
    rec._write_candle(InstrumentKey.index("NIFTY"), b)
    assert "flattrade_ws" in SOURCES and "flattrade_hist" in SOURCES
    got = load_bars(
        db, "INDEX|NIFTY", "1m", "flattrade_ws", dt.date(2026, 11, 30), dt.date(2026, 11, 30)
    )
    assert got == [b]


def test_an_empty_nse_feed_time_after_the_close_gives_no_tick() -> None:
    # seen on the server 2026-12-08 after 15:30: ft ~ 315,513,000 (1 Jan 1980 IST)
    m, cache = fmap(), QuoteCache()
    msg = {"t": "tk", "e": "NSE", "tk": "26000", "lp": "25935.35", "ft": "315513000"}
    assert parse_feed(msg, m, cache, NOW) is None
    future = str(int(NOW.timestamp()) + 3600)
    assert parse_feed({**msg, "ft": future}, m, cache, NOW) is None
    ok = str(int(NOW.timestamp()) - 2)
    t = parse_feed({**msg, "ft": ok}, m, cache, NOW)
    assert t is not None and t.exchange_ts == dt.datetime.fromtimestamp(int(ok), dt.UTC)


def test_todays_index_daily_bar_takes_the_official_close_after_1530() -> None:
    # D106: NSE's closing value differs from the last minute's close
    rows = [
        {
            "stat": "Ok",
            "time": "30-11-2026 15:29:00",
            "into": "24000",
            "inth": "24010",
            "intl": "23990",
            "intc": "24005",
            "intv": "0",
        },
        {
            "stat": "Ok",
            "time": "30-11-2026 09:15:00",
            "into": "23950",
            "inth": "23960",
            "intl": "23940",
            "intc": "23955",
            "intv": "0",
        },
    ]

    def reply(call: Any) -> Any:
        return {"stat": "Ok", "lp": "24012.40"} if call[0] == "GetQuotes" else rows

    day = dt.date(2026, 11, 30)
    after = dt.datetime(2026, 11, 30, 10, 40, tzinfo=dt.UTC)  # 16:10 IST
    c = client(FakePi(reply))
    c.now = lambda: after
    d = c.history("NSE:NIFTY50-INDEX", "D", day, day)
    assert d[0].close == 24012.40 and d[0].high == 24012.40 and d[0].open == 23950
    c.now = lambda: NOW  # 10:30 IST: the day is not over, the minute close stays
    assert c.history("NSE:NIFTY50-INDEX", "D", day, day)[0].close == 24005


def test_a_new_day_high_the_snapshots_missed_becomes_a_tick() -> None:
    # D112: snapshots ~1 s apart can miss a wick; the day high/low fields still report it
    from app.adapters.flattrade.data import day_extreme_ticks

    m, cache = fmap(), QuoteCache()
    ack = {
        "t": "tk",
        "e": "NSE",
        "tk": "26000",
        "lp": "24000",
        "h": "24010",
        "l": "23950",
        "ft": str(FT),
    }
    assert day_extreme_ticks(ack, None, m, NOW) == []  # never from the first snapshot
    parse_feed(ack, m, cache, NOW)
    prev = cache.get("NSE", "26000")
    upd = {"t": "tf", "e": "NSE", "tk": "26000", "lp": "24008", "h": "24015", "ft": str(FT + 1)}
    [x] = day_extreme_ticks(upd, prev, m, NOW)
    assert float(x.ltp) == 24015 and x.key == InstrumentKey.index("NIFTY")
    low = {"t": "tf", "e": "NSE", "tk": "26000", "lp": "23955", "l": "23940", "ft": str(FT + 2)}
    assert [float(t.ltp) for t in day_extreme_ticks(low, prev, m, NOW)] == [23940]
    # a new high that IS the snapshot price adds nothing; options are left alone
    same = {"t": "tf", "e": "NSE", "tk": "26000", "lp": "24020", "h": "24020", "ft": str(FT + 3)}
    assert day_extreme_ticks(same, prev, m, NOW) == []
    exch, tok = m.scrip(CE)
    opt_prev = {"lp": "100", "h": "110", "ft": str(FT)}
    opt = {"t": "tf", "e": exch, "tk": tok, "lp": "105", "h": "115", "ft": str(FT + 1)}
    assert day_extreme_ticks(opt, opt_prev, m, NOW) == []
