# NSE trading calendar

From Phase 2 the engine **refuses new entries** if `nse_<year>.yaml` for the current
year is missing or has an empty `verified_by` (brief section 14.5). The recorder keeps
recording either way. Nothing here is scraped from NSE.

Phase 1's recorder runs on weekdays and simply records nothing on a holiday, so it does
not need this file. Paper trading in Phase 2 does.

## Yearly checklist (do this every December, and when NSE announces a change)
1. Open NSE's official "Trading Holidays" circular for the coming year (nseindia.com →
   Resources → Exchange Communication → Circulars; search "trading holidays").
2. Copy `nse_TEMPLATE.yaml` to `nse_<year>.yaml`.
3. Enter every **Equity / Equity Derivatives** holiday date (not the clearing holidays).
4. Add any special sessions (e.g. Muhurat trading) under `special_sessions`, with times.
5. Set `verified_by` and `source_circular`, commit, and open a PR.

Backtests do not use this file for past years: trading days in history are taken from
the dates on which index futures actually traded in the downloaded data.

## Optional sections (2027 on)
- `long_weekend: true` on a holiday entry: highlight only.
- `settlement_holidays`: trading is open; only clearing/fund settlement is shut.
- `weekend_holidays`: holidays on Saturday/Sunday, for the record.

## Telegram notices (D170)
The watchdog reads these files and sends, on the last trading day before a holiday at
18:00 IST, the whole closed stretch (e.g. a long weekend) and the next trading day; on the
holiday morning at 08:45 a short note; and the evening before a settlement holiday a note
that trading stays open. Times: `telegram.holiday_notice` and `telegram.login_reminder`.

