# Broker notes

Facts about external APIs, each with its source and the date it was read. Anything not
read from an official page is marked **UNVERIFIED** and must be confirmed before code
depends on it. Update entries in place; don't duplicate.

Status legend: ✅ read on an official page · ⚠️ UNVERIFIED (lead only) · ❌ not found

---

## Regulatory (SEBI retail algo framework, effective 1 Apr 2026)

| Fact | Status | Source (read 2026-11-27) |
|---|---|---|
| Orders accepted only from a registered App ID mapped to a whitelisted static IP | ✅ | support.fyers.in — "What are the new SEBI rules for retail algo trading from April 01 2026" (updated 31 Mar 2026) |
| Static-IP validation applies to *order* requests | ✅ | same |
| Daily 2FA; "continuous refresh-token sessions will not be supported" | ✅ | same |
| Max 10 orders/second; beyond may be rejected | ✅ | same; Fyers plans-and-limits page |
| Market orders are converted to MPP (market price protection) orders at Fyers | ✅ | same. **We still never send market orders** (brief section 24) |
| Flattrade: only LMT and SL-LMT allowed; no cover/bracket orders | ✅ | flattrade.in/kosh/…api-version-2-launch (8 Jan 2026) |
| SEBI / NSE circular text itself | ❌ | sebi.gov.in returned 403, nseindia.com returned 503 |

---

## Fyers API v3 (data broker; second execution broker)

Docs root: https://fyers.in/api-docs/v3/ (pages say "Last updated on October 14, 2026").

### Auth
| Fact | Status | Source |
|---|---|---|
| Step 1: `GET /api/v3/generate-authcode` with `client_id` (app id, e.g. `XXXX-100`), `redirect_uri` (must match the app's), `response_type=code`, `state` (random, verify on return). Example host `https://api-t1.fyers.in`. | ✅ | …/authentication/individual-app/generate-auth-code/ |
| Redirect carries `auth_code` and `state`; response attributes also list `s`, `code`, `message` | ✅ | same |
| Literal redirect containing `code=200` next to `auth_code=` | ⚠️ | Your field note (brief 3.3). Not shown on the doc page. The parser takes **only** `auth_code` and tests the trap |
| Step 2: `POST /api/v3/validate-authcode`, JSON `{grant_type: "authorization_code", appIdHash, code}` | ✅ | …/validate-auth-code/ |
| `appIdHash` = SHA-256 of `app_id:app_secret` (the example uses the colon form; the attribute table says "api_id + app_secret") | ✅ / ⚠️ | same. Contract test in Phase 1 against your recorded exchange |
| Response includes `access_token` (and `refresh_token` in the example, though refresh sessions are no longer supported) | ✅ | same |
| Header for every call: `Authorization: <app_id>:<access_token>` | ✅ | …/api/authentication/ |
| Token expires daily at **06:30 IST**; log in after 06:30 | ✅ | same |
| Auth error codes: -8 expired, -15 invalid, -16 auth failure, -17 invalid/expired | ✅ | troubleshooting guide |
| Login endpoint: 10 requests per 2 minutes, else IP may be temporarily blocked | ✅ | troubleshooting guide |

### Apps and static IP
| Fact | Status | Source |
|---|---|---|
| Only **App Type 200** (App ID ending in `-200`) can place orders | ✅ | troubleshooting guide |
| Static IP is set in the API dashboard (https://fyers.in/web/api-dashboard/user-apps); can be changed **once in 7 days**; one IP normally maps to one user | ✅ | troubleshooting guide |
| Do **not** use the "Automate" webhook route | brief | brief section 3.3 / 24 |
| Whether order book / positions / funds calls work from a non-registered IP | ❌ | Not stated. Only order requests are said to be IP-checked. Test on the laptop in Phase 2 (read-only call) |

### Rate limits (plans page)
| | Standard | Prime |
|---|---|---|
| Data APIs | 5/s, 50/min, 5,000/day | 10/s, 500/min, 500,000/day |
| Transaction + user-info APIs | 10/s, 200/min, 100,000/day | 10/s, 500/min, 500,000/day |
| Data WebSocket symbols (per user, all connections) | 100 | 5,000 |
| Penalty | per-minute limit exceeded > 3 times in a day → blocked for the rest of the day | |
| Over-limit response | HTTP 429 with `Retry-After` / `X-Retry-After-Ms` | |
Source: https://fyers.in/api-docs/v3/getting-started/plans-and-limits/ ✅ (which endpoint is in which category is inferred).

### Historical data ✅ (…/market-data/historical-data/)
- SDK: `fyers.history(data={...})`. Params: `symbol`, `resolution`, `date_format` (0 epoch / 1 yyyy-mm-dd), `range_from`, `range_to`, `cont_flag` (1 = continuous futures/options), `oi_flag` (1 = add OI).
- Resolutions: `5S,10S,15S,30S,45S`, `1,2,3,5,10,15,20,30,60,120,240`, `D`/`1D`, `1W`, `1M`.
- Per request: minute resolutions **≤ 100 days**; daily/weekly/monthly **≤ 366 days**; seconds 30 trading days.
- Depth: Standard: daily 5 years, **intraday last 1 year**. Prime: daily 25+ years, intraday 5+ years.
- Candle = `[epoch, open, high, low, close, volume(, oi)]`. To avoid a partial candle, set `range_to` at least one bar before now.
- Expired option contracts return "Invalid symbol" (your field note, brief 3.3) ⚠️; the plans page also limits expired F&O intraday to 10 requests/day on Standard.

### Option chain ✅ (…/market-data/option-chain/)
- Params: `symbol`, `strikecount` (≤ 50 each side), `timestamp` (expiry), `greeks="1"` for greeks.
- Response: `optionsChain[]` (first element is the underlying, `strike_price = -1`), `expiryData[]` (`date` DD-MM-YYYY, `expiry` epoch), `indiavixData`, `callOi`, `putOi`.
- Per strike: `ask, bid, ltp, oi, oich, prev_oi, volume, option_type, strike_price, symbol, fyToken`; with greeks: `delta, gamma, theta, vega, iv`.
- India VIX symbol: `NSE:INDIAVIX-INDEX`.

### Orders ✅ (…/order-placement/sync/single-order/)
- Fields: `symbol, qty, type, side, productType, limitPrice, stopPrice, validity, disclosedQty, offlineOrder, stopLoss, takeProfit, orderTag, isSliceOrder`.
- `type`: 1 Limit, 2 Market (MPP), 3 Stop/SL-M (MPP), **4 Stop-limit (SL-L)**. We use only 1 and 4.
- `side`: 1 buy, −1 sell. `productType`: `INTRADAY`, `CNC` (equity), `MARGIN` (derivatives carry), `MTF`. `validity`: `DAY` / `IOC`.
- Prices must be multiples of tick size; F&O qty must be a multiple of lot size.
- **`orderTag`: 1–30 letters or digits, no spaces/special characters, not the client ID, not "Untagged".** Our tags are 14–16 alphanumerics (`app/core/tags.py`).
- Response `id` = order number. **Code 201 = request made but not acknowledged → check the order book before retrying** (invariant 5).
- Place + modify + cancel together share the 10/s limit.
- Modify = PATCH /orders/sync `{id, type (always required; may change → modify-to-exit works), limitPrice, stopPrice, qty}`; cancel = DELETE `{id}` ✅ (read 2026-11-30). Both can answer 201 = not acknowledged.
- Order book: GET /orders, optionally `order_tag=1:<tag>` ✅. **Tags come back prefixed `1:`** (ours) or `2:` (Fyers-generated; `2:Untagged`). Fields: `id, symbol, qty, filledQty, remainingQuantity, limitPrice, stopPrice, tradedPrice (avg), type, side, status, message, orderTag, productType`. Status: 1 cancelled, 2 traded, 4 transit, 5 rejected, 6 pending, **7 expired** (3 unused). The book does not say whether a stop-limit has triggered.
- Positions `netPositions[]`: `symbol, netQty, netAvg, productType, realized_profit`. Holdings `holdings[]`: `symbol, quantity, remainingQuantity, costPrice, isin`. Funds `fund_limit[]` rows by `title` ("Available Balance", "Utilized Amount").
- Adapter: `app/adapters/fyers/execution.py` (tests with an SDK stand-in only).
- ⚠️ Not stated in the docs: whether a modify's `qty` is the total order quantity or the
  pending part. The adapter sends the total (as Flattrade documents). Check on the first
  live day before relying on a quantity modify; the engine only modifies quantity when a
  partial entry fill resizes the stop.
- The SDK turns network failures into `{"s": "error", "code": -99 or an HTTP status}`
  (review 2026-11-30): a place answered like that is treated as UNCERTAIN and looked up.
- Positions: GET; exit-position endpoints exist (DELETE). **We never use "exit position" endpoints**; every exit is our own tagged LMT order.
- Error codes: -50 invalid params, -51 invalid order id, -99 order rejected, -300 invalid symbol, -429 rate limit.

### Symbology ✅ (…/appendix/symbology-format/)
- Equity: `NSE:SBIN-EQ`.
- Futures: `NSE:NIFTY20OCTFUT` = `{Ex}:{Underlying}{YY}{MMM}FUT`.
- Monthly options: `NSE:NIFTY20OCT11000CE` = `{Ex}:{Underlying}{YY}{MMM}{Strike}{CE|PE}`.
- Weekly options: `NSE:NIFTY2010811000CE` = `{Ex}:{Underlying}{YY}{M}{dd}{Strike}{CE|PE}`, with `M` = 1–9, `O` (Oct), `N` (Nov), `D` (Dec).
- Index: `NSE:NIFTY50-INDEX`, `NSE:NIFTYBANK-INDEX`, `NSE:INDIAVIX-INDEX` ✅ (all three are in the real NSE_CM master, 2026-11-27; underlying names `NIFTY`, `BANKNIFTY`, `INDIAVIX`).
- **We never build these strings.** Instruments are mapped from the symbol master by key; this table exists only to read and test the master.

### Symbol master ✅ (…/symbol-master/symbol-master-file/)
- CSV: `https://public.fyers.in/sym_details/NSE_FO.csv` (derivatives), `NSE_CM.csv` (cash).
- Columns, in order: Fytoken, Symbol details, Exchange instrument type, Minimum lot size, Tick size, ISIN, Trading session, Last update date, Expiry date, Symbol ticker, Exchange, Segment, Scrip code, Underlying symbol, Underlying scrip code, Strike price, Option type (CE/PE/XX), Underlying FyToken, reserved ×3.
- Freeze qty (`qtyFreeze`) is only in the JSON master.

### Verified from the real symbol master (downloaded 2026-11-27, master dated 2026-11-26) ✅
Excerpts are committed as test fixtures in `tests/fixtures/fyers/`.
- 21 columns, as listed above. Instrument type codes: **0 equity, 10 index, 11 index
  future, 13 stock future, 14 index option, 15 stock option**.
- Expiry column = epoch at 15:40 IST of the expiry day.
- NIFTY: lot **65**, futures tick 0.1, options tick **0.05**, strike step **50**, weekly
  expiries on **Tuesday** (e.g. 1, 8, 15 Dec 2026).
- BANKNIFTY: lot **30**, futures tick 0.2, strike step **100**, **monthly options only**
  (29 Dec 2026, 25 Jan 2027, ...).
- **Holiday shift seen in real data:** the January 2027 monthly expiry is **Monday 25 Jan**,
  because Tuesday 26 Jan is Republic Day. This is why expiries are always read from the
  master.
- Equities: `NSE:RELIANCE-EQ` etc., ISIN in column 5, series from the `-EQ` suffix.
- `public.fyers.in` is reachable without login (it's how this was checked).

### Verified from the `fyers-apiv3` 3.3.0 SDK source ✅
- Auth: `SessionModel.generate_authcode()` builds `https://api-t1.fyers.in/api/v3/generate-authcode?...`;
  `generate_token()` POSTs `{grant_type, appIdHash = sha256("app_id:secret"), code}` to
  `/api/v3/validate-authcode`. Our `app_id_hash` is tested against the SDK's own.
- REST data host `https://api-t1.fyers.in/data` (`/history`, `/quotes`, `/options-chain-v3`).
- The SDK writes `fyersApi.log` / `fyersRequests.log` / `fyersDataSocket.log` into
  `log_path`. We pass `logs/fyers` (git-ignored) and level ERROR. The request log records
  only status and endpoint, never the auth header; the socket code does not log the token.
- Data socket URL `wss://socket.fyers.in/hsm/v1-5/prod`; `reconnect=True` retries up to 50
  times; methods `connect`, `subscribe(symbols, data_type)`, `close_connection`, `is_connected`.
- Tick fields (from `map.json`): equity/F&O `ltp, vol_traded_today, last_traded_time,
  exch_feed_time, bid_size, ask_size, bid_price, ask_price, ...`; index `ltp,
  prev_close_price, exch_feed_time, high/low/open_price`. **The SDK removes `OI` from
  F&O ticks**, so OI comes only from option-chain snapshots.
- **Verified with real responses recorded 2026-11-28** (`tests/fixtures/fyers/recorded/`,
  `tests/test_fyers_recorded.py`):
  - option chain: `{"code","data","message","s"}`, with `data.optionsChain` (element 0
    = underlying, `strike_price` -1, `fp` = futures price), `data.expiryData[]` (`date`,
    `expiry` epoch, `expiry_flag` W/M), `data.indiavixData.ltp`, `data.callOi`/`putOi`.
    With `greeks=1`, each strike has `greeks.{delta,gamma,theta,vega,iv}`; **iv is in
    percent**.
  - history: candle time = candle OPEN, epoch seconds; daily candles are stamped 00:00 UTC;
    futures with `oi_flag=1` add OI as a 7th column; **index candles now carry volume**.
  - socket: `exch_feed_time` is epoch seconds; control messages are `cn`, `ful` (full
    mode on), `sub` and a final untyped "Connection Closed"; **quotes arrive after
    15:30** (futures to 15:40, index to 15:59).
  - redirect: the real address carries `s=ok&code=200&auth_code=...&state=...`. The
    `code=200` trap is real; only `auth_code` is used.

### Data WebSocket ✅ (…/websockets/data-socket/overview/)
- Python: `from fyers_apiv3.FyersWebsocket import data_ws`; `FyersDataSocket(access_token="appid:token", litemode=False, reconnect=True, on_message=…)`; `subscribe(symbols=[…], data_type="SymbolUpdate" | "DepthUpdate")`.
- Message types: `sf` (equity/option), `if` (index), `dp` (depth).
- Tick fields: `symbol, ltp, open/high/low_price, prev_close_price, vol_traded_today, last_traded_time, bid_price, ask_price, bid_size, ask_size, last_traded_qty, tot_buy_qty, tot_sell_qty, avg_trade_price`. Sample payloads also show `exch_feed_time` ⚠️ (not in the attribute table). We will use the exchange timestamp, never receive time, for candle building.
- WSS URL not shown (the SDK handles it).

### SDK
- PyPI `fyers-apiv3` ✅ (sdks-and-libraries page); import `fyers_apiv3`. Version 3.3.0 downloaded from PyPI on 2026-11-27 and pinned `>=3.3,<4`. Data-socket limits need ≥ 3.1.0.
- Measured import cost: ~44 MB RSS (REST + data socket).

---

### App types (re-checked 2026-11-27, …/getting-started/create-an-app/individual-app/) ✅
- Dashboard: https://fyers.in/web/api-dashboard/user-apps (the old myapi.fyers.in link
  now redirects to the docs).
- **Non-trading app** ("Create non-trading app"): data only, no static IP, any number of
  them. Fields: App name, Redirect URL, optional webhook. This is what Phase 1 uses.
- **Trading app**: one per user, activated (not created) under My apps; needs a primary
  static IP (secondary optional); IPs can't be changed for 7 days after setting. Phase 3.

## Flattrade Pi API v2 (execution broker; data broker since D102)

**Docs read 2026-11-30** at https://pi.flattrade.in/docs (version 2.0, "Last Updated 31st
Mar, 2026"), rendered with a headless browser, plus Flattrade's "Document to get token
using API" and its Postman collection. ✅ below = stated there. Adapter:
`app/adapters/flattrade/`, tests `tests/test_flattrade.py` (fixtures only, no real call).

### Verified from the docs ✅
- REST base `https://piconnect.flattrade.in/PiConnectAPI/<Endpoint>` (renamed from
  `PiConnectTP`; old URL rejected). POST body `jData=<json>&jKey=<token>`.
- Login: `https://auth.flattrade.in/?app_key=<API key>` → redirect `?request_code=...`
  (lives a few minutes) → POST `https://authapi.flattrade.in/trade/apitoken` JSON
  `{api_key, request_code, api_secret: SHA-256(api_key + request_code + api_secret)}`
  → `{token, client, status: "Ok"}`. **The token is returned only to the API key's
  registered static IP**, so the execution login runs on the server. Tokens are
  cleared 05:00–06:00 IST; log in after 06:00.
- API key: created at wall.flattrade.in → Pi → "Create new API key"; "less than 10
  orders per second" type needs primary static IP (secondary optional), app name,
  redirect URL, optional postback URL; approval is manual ("Pending").
- PlaceOrder fields: `uid, actid, exch (NFO), tsym, qty, prc, trgprc (SL only), dscqty,
  prd (I = MIS, C = CNC, M = NRML), trantype B/S, prctyp LMT / SL-LMT, ret DAY,
  remarks (our tag; length limit not stated), ordersource API` → `norenordno`.
- ModifyOrder: `exch, norenordno, tsym, qty (TOTAL incl. filled), prc, prctyp, ret,
  trgprc, uid`. **`prctyp` can be modified (LMT ↔ SL-LMT)** → modify-to-exit (P2) works.
- CancelOrder: `uid, norenordno`. OrderBook / SingleOrdHist: `status, fillshares,
  avgprc, rejreason, remarks, prctyp, trgprc, cancelqty`. Status values shown: "Open",
  "REJECT", "COMPLETE"; order updates name "New, Replaced, Complete, Rejected". No full
  list → anything else maps to UNKNOWN and is looked up.
- PositionBook: `netqty, netavgprc, rpnl, urmtom, prd`. Holdings: `exch_tsym[], holdqty,
  btstqty, upldprc` (prd required). Limits: `cash, marginused, ...`.
- Errors: `stat: Not_Ok` + `emsg`; empty books come back as `Error Occurred : 5 "no data"`;
  expired session: "Session Expired : Invalid Session Key".
- **Rate limits: orders 10/s and 40/min; other calls 40/s and 200/min.** Config
  `rate_limits.order_ops_per_minute` defaults to 40 (D63).
- Order updates: WebSocket `wss://piconnect.flattrade.in/PiConnectWSAPI/` (connect
  payload `t: "a"`, `accesstoken`; order subscription `t: "o"`, no acknowledgement) and a
  postback URL. **We poll the order book instead** (`app/brokers/poller.py`, D64).
- Scrip master (public CSV): `https://flattrade.s3.ap-south-1.amazonaws.com/scripmaster/
  Nfo_Index_Derivatives.csv` with `Exchange,Token,Lotsize,Symbol,Tradingsymbol,
  Instrument,Expiry,Strike,Optiontype` (e.g. `NIFTY08DEC26C24000`, expiry `08-DEC-2026`).
  **No tick-size column**: tick size comes from the Fyers master for the same key, and
  ATM±10 strikes of the next two expiries are cross-checked between the two masters at
  start (section 14.3); any mismatch blocks LIVE.

### Market data (read 2026-12-08 at pi.flattrade.in/docs, sections 3.1, 3.4, 3.6, 6, 8.2) ✅
- TPSeries `{uid, exch, token, st, et, intrv 1/3/5/10/15/30/60/120}` -> list, newest first,
  `{stat, time "DD-MM-YYYY hh:mm:ss", into, inth, intl, intc, intvwap, intv, intoi, v, oi}`.
  ⚠️ whether `time` is the candle's start is not stated (assumed; check with
  `algo-tool flattrade_probe`). No daily interval: daily bars are built from minutes.
- GetQuotes `{uid, exch, token}`: one scrip per call; `lp, bp1..5, sp1..5, bq1, sq1, ...`.
- GetIndexList `{uid, exch: NSE}` -> `values[{idxname, token}]`; sample: Nifty 50 26000,
  Nifty Bank 26009, India VIX 26017 (the same codes as the scrip-code column of Fyers'
  NSE_CM master).
- GetOptionChain returns contracts only (tsym, token, strike, lot, tick), no prices.
- WebSocket `wss://piconnect.flattrade.in/PiConnectWSAPI/` (the old `PiConnectWSTp` is
  rejected): connect `{t:a, uid, actid, source:"API", accesstoken}` -> `{t:ak, s}`;
  touchline `{t:t, k:"NSE|26000#NFO|43210"}` -> one `tk` ack per scrip with the full
  snapshot, then `tf` updates carrying only the changed fields (`lp, bp1, sp1, bq1, sq1,
  v, oi, poi, ft` = feed time, epoch s); depth `{t:d}` adds 5 levels; heartbeat `{t:h}`
  every 30 s -> `hk`. Subscription limit: not stated.
- Rate limit for non-order calls: 40/s, 200/min (shared with the order-book polling).
  The data client uses its own 10/s, 120/min limiter.

### From the official v2 article ✅ (flattrade.in/kosh/flattrade-api-implementation-of-retail-algo-standards-api-version-2-launch, 8 Jan 2026)
- API keys can be generated only with a **redirect URL and a static IP**.
- Orders can be placed / modified / cancelled **only from the static IP**. (Read-only calls not mentioned.)
- Primary static IP mandatory, secondary optional; **either may be changed once per calendar week**; IPs must be unique across clients.
- "No change in our existing OAuth flow to generate a token every day."
- A v2 session disconnects any v1 session and vice versa. **Use v2 only.**
- One API key for non-registered algos (< 10 orders/second).
- Only limit and SL-limit orders; no cover or bracket orders.
- The WebSocket subscription process changed in v2 (details in the Pi docs).

### Earlier leads from a third-party client library (now superseded by the docs above)
- REST base `https://piconnect.flattrade.in/PiConnectAPI`; body `jData=<json>&jKey=<token>` (Noren style).
- Login `https://auth.flattrade.in/?app_key=<key>`; redirect gives `request_code`.
- Token `https://authapi.flattrade.in/trade/apitoken` with `api_key`, `request_code`, `api_secret = SHA-256(api_key + request_code + api_secret)`.
- WebSocket `wss://piconnect.flattrade.in/PiConnectWSAPI/`.
- Scrip master under `https://flattrade.s3.ap-south-1.amazonaws.com/scripmaster`.
- Endpoints: PlaceOrder, ModifyOrder, CancelOrder, OrderBook, SingleOrdHist, TradeBook, PositionBook, Holdings, Limits, GetQuotes, SearchScrip, GetOptionChain, TPSeries.
- Client tag field (`remarks`?) and its maximum length: unknown. Our tags are 14–16 alphanumerics.

### Still unknown
- Whether OrderBook / PositionBook work from a non-registered IP (the docs say only that
  the *token* is issued to the registered IP). Until known, SEMI on the
  laptop relies on your confirmation and marks trades `SELF_REPORTED` (brief 5.4).

### Charges ✅ (flattrade.in/charges, read 2026-11-27)
- Brokerage **NIL** in every segment.
- DP charge: "₹20 per debit transaction + GST" (the page says per *debit transaction*, not
  per scrip; which one applies to a multi-scrip sell day is ⚠️).
- STT, exchange, SEBI, stamp, GST rates match the consolidated table in `config/charges.yaml`.
- RMS square-off / call-and-trade: ₹50 + GST per order. Applies if Flattrade's RMS squares
  off a position we failed to close. Another reason for the 15:10 square-off.

---

## Extension points (not built; brief section 14.2)

| Broker | What an adapter would need |
|---|---|
| Angel One (SmartAPI) | API key + TOTP login; static IP registration for orders; its own scrip master (JSON); order tag field `ordertag` (length to check) |
| 5paisa | OAuth + daily login; scrip master CSV; static IP for orders |
| Upstox (API v2/v3) | OAuth daily token; instrument master JSON/CSV; static IP for orders; `tag` field on orders |
| Dhan (DhanHQ) | Access token; static IP for orders; `correlationId` as client tag; security-ID master CSV |
| TrueData | Market data only (no execution); paid; WebSocket + historical REST; would implement `BaseDataProvider` only |

Each needs: one adapter class implementing `BaseDataProvider` and/or `BaseExecutionBroker`
(`app/adapters/base.py`), one `routing` config entry, symbol-master fixture tests, and a
section in this file. All of the above is from general knowledge, ⚠️ unverified.

---

## Hosting facts (not a broker, kept here for the runbook)

| Fact | Status | Source (read 2026-11-27) |
|---|---|---|
| Lightsail Linux IPv4: $5 = 0.5 GB / 2 vCPU / 20 GB / 1 TB; **$7 = 1 GB / 2 vCPU / 40 GB / 2 TB**; $12 = 2 GB / 60 GB | ✅ | aws.amazon.com/lightsail/pricing |
| Mumbai gets half the listed transfer allowance | ✅ | same |
| Instances created on or before 29 Jun 2023 have 1 vCPU | ✅ | same |
| Static IP free while attached; $0.005/h when unattached (after 1 h); 5 per account | ✅ | aws.amazon.com/lightsail/faq |
| AWS Free plan: up to $200 credits; account closes after 6 months or when credits run out | ✅ | aws.amazon.com/free |
| Whether Lightsail is covered by Free-plan credits | ❌ | not confirmed |
| Tailscale Personal: free, non-commercial use, unlimited devices, up to 6 users | ✅ | tailscale.com/pricing |
