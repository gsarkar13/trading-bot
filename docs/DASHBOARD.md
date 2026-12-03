# Dashboard

The dashboard is served by the engine process at **http://127.0.0.1:8600** (this machine
only). It is a single page, dark, and works on a phone.

## First use

1. Set a password (stored only as a scrypt hash in `.env`):
   `python -m app.tools.set_password`
2. Start the engine (`deploy\windows_engine.bat`, or `python -m app.services.engine_service`).
3. Open http://127.0.0.1:8600 and log in.

Without a password the dashboard still opens on 127.0.0.1, but real-money actions
(arming, raising the mode ceiling to SEMI/LIVE, resetting breakers) are refused.

## Phone access to the server

Use Tailscale: put the server's Tailscale IP in `dashboard.extra_bind_hosts`. The engine
refuses to open any extra address until a password is set. Never bind to `0.0.0.0`.

## What is where

| Tab | Contents |
|---|---|
| Trade | top bar (engine RUNNING/PAUSED, mode ceiling, arming, host badge, prices, order-rate meter, P&L, breakers), **EMERGENCY FLATTEN ALL** (type `FLATTEN`), open positions with SL buttons, SEMI order tasks, chart (1m/15m, 200 EMA, PDH/PDL), latest checklist per strategy with the AI verdict |
| Live | today's trades (open first; a dot marks open ones). For the chosen trade: contract, entry, LTP, P&L now (at the bid), NIFTY stop/target, the broker-side SL, time in trade; the **option's 1-minute chart** (entry, broker SL and exit lines, entry/exit arrows) next to the **index chart** (200 EMA, signal/stop/target lines, PDH/PDL); the strategy checklist and the AI verdict. A new trade brings this tab forward (switch off with "open Live on a new trade"). "Show strategy (shadow) books" adds the per-strategy measurement trades. Read-only |
| Charts | one sub-tab per strategy with code (EMA200 hammer, PDH/PDL). The overlays come from the strategy's OWN indicator code with its current settings: EMA200 hammer shows the 1m EMA200 with its touch band, the 15m EMA200 trend line, futures RVOL bars against the threshold, a dot on every hammer / shooting star in the trend's direction (labelled ✓ when every condition before the OI check was met); PDH/PDL shows PDH, PDL and the breakout levels (level ± ATR buffer). Also its signals (arrows with the outcome), exits of its measurement trades, and stop/target of an open trade. 1/3/5/15-minute candles, 1, 2 or 5 days; "conditions on the latest candle" lists each rule's state. Updates every 15 s. Read-only |
| Charts → **+ chart** | free charts, as many as you like (remembered in this browser; × closes one). Any index (NIFTY, BANKNIFTY, India VIX) or any option ("option…": underlying, expiry, CE/PE, then **1 ITM / ATM / 1 OTM** or any strike), 1/3/5/15/60-minute or daily candles. Indicators from "+ indicator": EMA and SMA (period editable), VWAP, Bollinger, Supertrend, PDH/PDL on the candles; Volume, RSI, MACD 12/26/9, ATR as strips below. Index volume and VWAP use the near-month future's volume. Indicators are computed in your browser, not on the server. 1-minute charts refresh every 5 s, others every 15 s. Read-only |
| Options | live option chain (NIFTY; BANKNIFTY too): expiry, ±10/20/50 strikes, all columns or a compact phone view. Per strike: OI with a bar, change in OI, volume, IV, delta, gamma, theta, bid/ask, LTP with % change; in-the-money cells shaded, ATM row outlined, max-pain strike marked. Summary: spot, future, VIX, ATM, PCR (OI and volume), max pain, highest call OI (resistance), highest put OI (support), total OI and change. Tap a price to chart that option. Refreshes every 5 s while open; if the broker's request budget is needed for trading, the last chain stays on screen marked as such. Read-only |
| Backtest | the **Backtest Lab** (its own always-on service, `http://<server>:8601`, same password; shown in this tab). All 113 strategies listed by family with checkboxes (all ticked), a date range (empty = all stored history), **Run**. Runs outside market hours only (a run asked for during 08:30-15:45 on a weekday starts by itself at 15:45), one at a time, at low priority. Each report: verdict counts, the top 15 with plain-language reasons, and **Download spreadsheet** (Ranking, Read me, Monthly, Trades, Strategies). Read-only: it never trades |
| Strategies | strategies table (on/off, requested and effective mode with the reason, gate, warm-up, priority arrows), books vs the PDH/PDL baseline, AI what-if |
| Ledger | every closed trade: gross, itemised charges (hover), net, rule-compliance score, overrides, `SELF_REPORTED` |
| Events | event console, filter by category |
| Review | end-of-day journal and AI review |
| Settings | which keys are set (never any part of a key), AI/data/execution slots, routing, risk, gate thresholds - read-only (D56) |

Rules the dashboard enforces:
* Every button that changes something sends `X-Algo: 1`; other websites can't (CSRF).
* Real-money actions need a password login within the last 5 minutes.
* Moving a stop is allowed only toward the price; each move is a logged rule override
  and lowers that trade's compliance score by 25.

## Building the UI (developers only)

The server never needs Node.js: the built files in `app/api/static/` are committed (D8).
After changing `frontend/src/`:

```
cd frontend
npm install
npm run build
```
