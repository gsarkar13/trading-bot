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

## What is where (D97: phone first, bottom bar; side rail on a wide screen)

| Screen | Contents |
|---|---|
| **Today** | NIFTY, India VIX, system lights (data, engine, limits, static IP); today's P&L card (paper, or real when armed); SEMI tasks; open positions with P&L, entry to LTP, a stop-to-target bar and stop buttons (to cost, trail, +/-5); EXIT ALL (type FLATTEN); latest signals, tap + for the full checklist and the AI verdict |
| **Trades** | book picker (paper book, real money, per strategy, test pilot); the latest daily check; a month calendar coloured by day P&L; the chosen day's trades and the signals not taken with their reason |
| **Strategies** | one coloured card per strategy: on/off, effective mode and why, gate progress (x/40), its own paper P&L; tap for win rate, per-trade, worst run, mode PAPER/SEMI/LIVE and priority |
| **Charts** | today's trades (option and index charts), strategy charts and free charts, index chart, option chain |
| **More** | controls (pause/resume entries, highest mode today, arm real money), Backtest Lab, Review (journal, gate, books), Ledger, Events, Settings |

The always-on view on port 8601 has the same look: Trades, Strategies (read-only), Charts,
Lab and More.

## Building the UI (developers only)

The server never needs Node.js: the built files in `app/api/static/` are committed (D8).
After changing `frontend/src/`:

```
cd frontend
npm install
npm run build
```
