# Runbook

Plain steps for running the platform. Real money stays off until a strategy's gate
passes (docs: dashboard → Strategies → "Real-money gate") **and** you arm it for the day.
The first live session is yours to run, with 1 lot.

---

## 1. The server (AWS Lightsail, Mumbai)

### 1.1 Create it (once)
1. AWS console → Lightsail → **Create instance** → Region **Mumbai (ap-south-1)** →
   Linux/Unix → OS only → **Ubuntu 24.04 LTS** → plan **$7 (1 GB RAM, 2 vCPU, 40 GB)**.
2. **Networking → Create static IP** → attach it to the instance. Note it down: this is
   the IP you register with both brokers. (A static IP is free while attached; detached
   it costs $0.005/hour.)
3. **Networking → IPv4 firewall:** delete every rule except **SSH (22)**. Nothing else is
   opened; you reach the dashboard through Tailscale.
4. Connect with the browser SSH button (or your own SSH key).

### 1.2 Billing safety (once)
- Payment method: UPI AutoPay or a card.
- **Billing → Budgets:** a monthly budget alert at, say, $10.
- If you started on the AWS **Free plan**: upgrade to **Paid before month 5**. A Free-plan
  account is closed after 6 months or when credits run out, and the server and the
  static IP go with it.

### 1.3 Tailscale (phone → dashboard), once
1. On the server: `curl -fsSL https://tailscale.com/install.sh | sh` then
   `sudo tailscale up` and open the link it prints.
2. Install Tailscale on your phone and log in with the same account.
3. `tailscale ip -4` on the server gives its Tailscale address (100.x.y.z). Put it in
   `config/host.yaml` under `dashboard: extra_bind_hosts: ["100.x.y.z"]`.
   The engine refuses to listen there until a dashboard password is set.

### 1.4 Code and setup, once
In the server's terminal (Lightsail → Instances → the terminal icon), as the `ubuntu` user.
The repository is public, so no GitHub key is needed. The code lives in the service
user's home (`/home/algo`, private to it), so every step below runs through `sudo`.

1. **Code and system setup** (one paste; about 5 minutes; India time + NTP, 1 GB swap,
   Python 3.12, database, systemd units, the 08:50 timer, the `algo-unlock` and
   `algo-tool` commands):

       sudo useradd --system --create-home --shell /usr/sbin/nologin algo 2>/dev/null; sudo -u algo -H git clone -b main https://github.com/gsarkar13/trading-bot.git /home/algo/trading-bot && sudo bash /home/algo/trading-bot/deploy/linux_setup.sh

2. **Your settings** (guided; you type each value, typing of secrets is hidden):

       sudo bash /home/algo/trading-bot/deploy/linux_configure.sh

   It asks, in order: Fyers App ID, App Secret and Redirect URL (as in your Fyers app),
   the Telegram bot token (from @BotFather; Enter skips), the static IP; then a dashboard
   password; logs the server in to Tailscale (open the link it shows); the vault
   passphrase (`algo-unlock`); and your Telegram chat id (send `/start` to your bot).
   Safe to run again: Enter keeps each current value.

The server starts as a `research` instance: paper trading only. Real money also needs the
static IP registered with both brokers (section 2) and `instance_role: execution` in
`config/host.yaml`.

Other tools run the same way: `sudo algo-tool <tool> [args]`, e.g. `sudo algo-tool login`
(Fyers login by hand), `sudo algo-tool configure_host --check`.

### 1.5 The vault passphrase after a reboot
Your broker tokens are stored encrypted. The passphrase is **never stored on disk**.
After every server reboot, run once:

    sudo algo-unlock

It keeps the passphrase in a small RAM-only folder (`/run/algo`, mounted so it can't be
swapped to disk, wiped at reboot). Until you do this, nothing logs in or trades: the
08:50 timer skips the day. If you unlock on a weekday between 08:00 and 15:30 it starts
the engine at once, so after a **mid-day reboot** run `sudo algo-unlock` straight away
(open positions keep their broker-side stops meanwhile, but the 15:10 square-off needs the
engine running).

**Never type it again after restarts (D83, the trader's choice).** Run once, on a laptop
or in an SSH app (Termius) - a phone's browser terminal cannot type hidden input:

    sudo algo-unlock --remember

It checks the passphrase against the vault, unlocks, and remembers it in
`/etc/algo/vault.pass` (root only). From then on the server unlocks by itself after every
restart, starts the bot, and starts the engine if it is a trading day. Price: anyone with
root on the server, or a copy of its disk (a Lightsail snapshot), can open the vault. To
go back to typing it after restarts: `sudo algo-unlock --forget`.

**You are told when this is needed (D82).** At every boot the server sends you a Telegram
message ("The server restarted ... the vault is LOCKED ... sudo algo-unlock"); this needs
no vault (the bot token is in `.env`). If it is still locked at 08:20 on a trading day
you get a reminder. The server **never restarts by itself after updates**: security
updates still install daily, and after the close the bot tells you when a restart is
waiting - do it in the evening or at a weekend (`sudo reboot`, then `sudo algo-unlock`).
If you unlocked after 08:50 and the engine did not start, start it by hand:
`sudo systemctl start algo-engine`.

Honest limits: anyone with root on the running server could read it from RAM, and the
running programs also hold it in their own memory, which the system could swap out under
memory pressure. That is the least-bad option without hardware key storage, and the
reason SSH is the only open port.

---

## 2. Registering the static IP with the brokers

Both brokers accept orders **only** from a registered static IP, and both limit how
often you can change it, so register the server's IP once and keep it.

- **Fyers:** API dashboard → create (or activate) the **trading** app (App ID ending in
  `-200`) → set the primary static IP. IPs cannot be changed for 7 days after setting.
  Put the trading app's ID/secret in `.env` (`ALGO_FYERS_APP_ID`, `ALGO_FYERS_APP_SECRET`).
- **Flattrade:** wall.flattrade.in → **Pi → Create new API key** → "less than 10 orders
  per second" → primary IP = the server's static IP; redirect URL = the same one you use
  for login (any page works: you paste the address back); optional postback URL: leave
  empty. Wait for approval ("Pending" → key shown). Put `ALGO_FLATTRADE_API_KEY`,
  `ALGO_FLATTRADE_API_SECRET` and `ALGO_FLATTRADE_USER_ID` in `.env`. The IP can be
  changed once a calendar week.
- **If the IP ever changes** (new instance, detached IP): update both brokers (mind the
  weekly limits) and `registered_static_ip` in `config/host.yaml`. Until they match, the
  static-IP check fails and LIVE stays off.

---

## 3. The daily routine

| Time (IST) | What happens | You |
|---|---|---|
| 07:00 (retries 07:30, 08:00, 08:35) | Flattrade logs in by itself; it serves market data AND orders (D101, D102) | nothing |
| 08:45 | Telegram login reminder, **only if no data broker is logged in** (Flattrade failed) | tap the Fyers link (the backup data broker) |
| 08:50 | engine starts (timer) on Flattrade data, else Fyers; Telegram says which | nothing |
| after logins | arming summary (only if a gate passed) | to use real money today: `/arm`, send back the 4-digit code |
| 09:15–15:10 | paper / real trading by the rules | watch, or not |
| 15:10 | everything intraday squared off | nothing |
| ~15:40 | journal, AI review, gate re-evaluated | read the Review tab when you like |

#### 3.0 Daily logins without manual input (D84-D87)
**Flattrade API key (once):** wall.flattrade.in -> Pi -> create an API key. Primary IP: the
server's static public IP **13.127.250.122** (never the private 172.26.x.x, which only
exists inside AWS). Secondary IP: leave empty if allowed. Redirect URL: any address works
for the automatic login (e.g. `http://localhost:8080`, Flattrade's own suggestion). Then
put the key on the server with `sudo algo-tool configure_host --flattrade`.

Once, on a laptop or in an SSH app (hidden input), store the credentials ENCRYPTED in the
vault - type them only there, never in chat:

    sudo algo-tool configure_host --flattrade  # Flattrade user id, API key, API secret
    sudo algo-tool autologin setup flattrade   # Flattrade user id, password, TOTP key
    sudo algo-tool autologin run --force       # test now: the result also goes to Telegram

**Market data comes from Flattrade (D102)**, so a normal day needs no tap at all. Check it
once after an update, only while the engine is stopped (after 15:40): Flattrade allows one
live data connection per login, so the check would cut the engine's feed (D116):

    sudo algo-tool flattrade_probe   # session, history, quotes, 20 s of live feed

After the close, see how good the day's data was (D104):

    sudo algo-tool data_compare      # Flattrade vs Fyers minutes, live feed gaps and delay

(For the Flattrade-vs-Fyers line, log in to Fyers once after 15:45 and run
`sudo algo-tool backfill --from <day> --to <day>` first.)

**Fyers is now only the backup** (used when the Flattrade login failed). It needs your own login each trading day (D86: Fyers disabled its refresh-token API
to comply with SEBI, and its web login has an anti-bot check): tap the Telegram login link
when the 08:45 reminder comes. **One tap, no pasting (D87):** run once
`sudo bash deploy/linux_fyers_redirect.sh` and follow its three printed steps (set the
printed https address as the Redirect URL in your Fyers app and in `configure_host`);
from then on, after you log in to Fyers the page says "Logged in" and the bot confirms. **Flattrade** logs in fully by itself (user id + password + TOTP, the requests of its
own login page); its TOTP key is the long key at web.flattrade.in -> Profile -> Security ->
TOTP, not a 6-digit code. If a broker REFUSES (wrong PIN/password), automatic login for it
stops that day so the account is not locked: log in with the link, fix the value with
`setup`, then `run --force`.
`sudo algo-tool autologin status` shows what is stored; `forget fyers|flattrade` removes it.

## 3.1 Once, on a new server: fill the history
The strategies need past 1-minute candles before they may signal (EMA200 about 24
trading days, PDH/PDL the previous day). A new server has none, so the engine warns
"only 0/9000 warm-up candles stored". After a day's Fyers login, **after 15:45**, run:

    sudo algo-tool backfill --from <date ~2 months back> --to <yesterday>

(the warning shows the exact dates). It asks for the vault passphrase, downloads from
Fyers in a few minutes, and can be re-run safely. Fyers keeps about a year of 1-minute
history. From then on the engine's own recorder keeps the history up to date.

Normal alerts: login reminder, "resumed …" after a restart, each paper entry/exit
(can be muted: `telegram.mute_paper_trade_alerts`), end-of-day summary.

---

## 3.2 Backtest Lab (any time outside market hours)
Open **http://100.67.62.112:8601** (or the dashboard's **Backtest** tab), log in with the
dashboard password, tick strategies (all are ticked), press **Run**, wait (about a minute
per few months of data for all strategies), then **Download spreadsheet**. More history
means more trustworthy results: after 15:45, `sudo algo-tool backfill --from <a year+ back>
--to <yesterday>` (Fyers keeps about a year of 1-minute data; older chunks are refused).
From the command line: `sudo algo-tool lab list` and
`sudo algo-tool lab run --ids all` (the spreadsheet lands in `reports/lab/`).
The tab groups the strategies as **Paper** and **Research**; the **Paper only** button
selects just the paper strategies (tick PDH/PDL under Research too to compare with the
baseline). The spreadsheet's **Paper** sheet ranks them on their own. Command line:
`sudo algo-tool lab run --ids paper,pdh_pdl_breakout`.
Status: `systemctl status algo-lab`; a run started by the tab logs to `reports/lab/last_run.log`.

## 3.3 The paper strategies (D77-D81)
Paper plan (D81): **₹2 lakh, nine strategies running together, 1 lot each** - Pivot R1/S1
15m, Narrow CPR 15m, Camarilla H4/L4 5m, EMA 9/21 15m, EMA200 1-minute pullback (volume >
average of 3), Supertrend (7,3) 15m, NR7 breakout, ORB 30 + ADX, Hammer/shooting star at
VWAP 15m - plus the **PDH/PDL breakout** as the baseline. Risk: ₹4,000 a trade (2%), 5% a
day, up to 6 positions and 10 trades a day, each strategy its own NIFTY position. A new
strategy starts switched OFF. After `update.sh`, on the next trading morning (the
dashboard runs from 08:50): dashboard -> **Strategies** tab -> switch ON the nine and the PDH/PDL breakout, switch OFF *EMA200 hammer + RVOL + OI pulse* (the old
1-minute version). Entries start at 09:30. Each strategy has its own shadow book, so the
gate (40 paper trades, 4 weeks, beats PDH/PDL) is judged per strategy. The Strategy
charts tab draws each one's levels (pivots, CPR, Camarilla, EMAs).

## 3.4 After hours: the read-only view (port 8601, always on)
**http://100.67.62.112:8601** (dashboard password) works 24x7, also at weekends:
Backtest, **Ledger**, **Events**, **Strategies** (read-only), **Review** and **Charts**
(strategy charts and index charts), all read from the database. Trading, positions, the
option chain and switching strategies on/off stay in the trading dashboard on **8600**,
which runs with the engine on trading days from 08:50.

## 3.5 Twin test: the live engine against the backtester (any time outside market hours)
```
sudo algo-tool twin                                   # the unseen period to yesterday
sudo algo-tool twin --from 2025-12-18 --to 2026-12-03 # the whole year, ~15 minutes
```
Every stored day goes through the real engine and through the backtester; their trades
are matched one by one. The summary prints matched/compared and a count per kind of
difference; `reports/twin/twin_<from>_<to>.csv` has one row per difference with the
engine's and the backtester's entry, exit and ₹. A clean run ends "match_pct": 100.0.
Send me the .csv (or the .json) when it is not 100%.

## 3.6 The test pilot (paper only, not a strategy)
Strategies tab → **TEST PILOT** → on. From 09:45 to 14:30 it opens a trade every 30
minutes in its own **TEST** book (paper only: never real money, no gate, outside the
limits and your P&L, no Telegram messages). Its trades appear in the Ledger and the
journal under the TEST book; they exist only to exercise the system every day.

## 3.7 The daily check (automatic, after the close)
At the end of each trading day the server backtests the day's own candles and compares
the result with what paper trading actually did; Telegram gets one message:
"Daily check: 7 of 7 trade(s) match" (🔵), or the differences with the reason, e.g.
"ema9_21_15m 11:15: BLOCKED: spread 2.1% > 1.5%". 🟠 means something looks like a bug
(a signal one side had and the other did not, a different exit, a position left open,
a critical alert): send me `reports/daily_check/<date>.json`. Rerun any day:
`sudo algo-tool daily_check --date 2026-12-08`.

## 3.8 Event days (no new entries)
Edit `config/calendar/events.yaml` (date, name, optional from/to IST), then
`sudo systemctl restart algo-engine` outside market hours. Open positions are unaffected.

## 3.9 Per-second archive and server health (D115)

- **Where it runs:** inside the engine, on its Flattrade connection (Flattrade allows only
  one per login, D116), 09:00-15:31 on Flattrade days. At 15:50 the day's files are joined.
- **Never run `flattrade_probe` while the engine runs:** it would cut the engine's feed (it
  refuses to).
- **Status:** `sudo algo-tool archive status` (size, days, paused or not).
- **Server panel:** the CPU/RAM/Disk bar at the top of both dashboards, or More -> Server.
- **Telegram:** 🟠 at 80%, 🔴 at 90% (CPU/RAM over 5 minutes, disk, monthly transfer),
  each with the plan to upgrade to. ⏸/▶ when the archive is paused/resumed. Upgrading is
  your decision: snapshot -> new bigger instance -> move the static IP, on a weekend.
- **Automatic trimming:** the oldest archive days are deleted at 90% disk, or after 3 days
  at 80%. Trading data (database, backups, reports) is never deleted.
- **Switch it off:** set `archive.enabled: false` in `config/host.yaml`.

## 3.10 Five years of real NIFTY option prices (D117)

1. After 15:45 (or any weekend time): `sudo algo-tool dhan_import` (downloads ~600 MB in
   yearly pieces, keeps ~1 GB; 5-15 minutes). `sudo algo-tool dhan_import --status` later.
2. Every day you log in to Fyers (weekends too): `sudo algo-tool dhan_check`. It uses the
   10 free Fyers requests of the day and prints how well each contract agrees.
3. After about 20 contracts over 2 years agree, the Lab uses these prices by itself. (Fyers'
   Standard plan serves expired 1-minute candles for about the last 2 years only.)
4. Gaps (D119): `sudo algo-tool dhan_import --gaps` shows them; once trusted they are filled
   by themselves (each `dhan_check` and every day at 15:50) from Fyers' check candles, the
   engine's own option candles and the per-second archive. `--fill` does it at once.
5. For 5-year backtests the index history is needed too:
   `sudo algo-tool backfill --from 2021-11-01 --to <yesterday>` (Fyers login), then
   `sudo algo-tool lab run --from 2021-11-01 ...` (after hours; it needs more memory).
6. Expiries (D125): `sudo algo-tool dhan_import --expiries` lists each year's NIFTY expiry
   dates, the ones moved by a holiday, and any day where the weekday rule or the option prices
   disagree. Backtests use this list.
7. Setup miner (D126), on the laptop only: `.venv\Scripts\python -m app.tools.mine` (a few
   minutes; the first run also reads the option volume, which takes longer). Writes
   `reports\miner\miner_<dates>_<stamp>.xlsx` (Summary, 1 lot, 2 lots, Day types, Years,
   Exits overall, Formations, Read me) and a `.json` of the surviving setups.
8. Option-chain study (D128), laptop: `.venv\Scripts\python -m app.tools.mine --chain`. Same
   report and luck check; files are named `chain_<dates>_<stamp>`.
9. Expiry days (Day0, D134), laptop, once: `.venv\Scripts\python -m app.tools.day0_import`
   (~1.5 GB downloaded, then deleted; ~10-20 minutes). Stores next week's real option
   candles for about half of all expiry days in `data\options_day0.db`, each day checked
   against the trusted history first; the nightly sync leaves that file alone. Both
   studies then price and read expiry days from it; an expiry day without it is not
   traded. `--status` lists the stored days.
10. Volatility timing (D135), laptop: `.venv\Scripts\python -m app.tools.mine --vol --luck 20`.
   Buys the ATM call, put or both (straddle) only when the option's implied volatility is
   low against how much NIFTY really moved (last 5/20 days, today); same report and luck
   check; files are named `vol_<dates>_<stamp>`.
11. Intraday momentum (D136), laptop: `.venv\Scripts\python -m app.tools.mine --momentum --luck 20`
   (files `momentum_...`). Any study takes `--itm N` to trade N strikes in the money
   (e.g. `--itm 2`; negative = out of the money; files get `_itmN`).
12. NIFTY stocks (D138), laptop, once: `.venv\Scripts\python -m app.tools.stocks_import`
   (~2.6 GB downloaded, then deleted; the 50 NIFTY stocks' 1-minute closes, Nov 2021 - 8 Apr
   2026, into `data\stocks_1m.db`; refused unless the data set's NIFTY matches ours). Then
   `.venv\Scripts\python -m app.tools.mine --breadth --luck 20` (files `breadth_...`).
13. Diagnostics (D141), any study: `--no-costs` (real option prices without spread,
   slippage or charges) or `--index` (the NIFTY move itself in points x 65, no option).
   Not tradable results: they show whether a signal knows direction at all, and how much
   of the loss is costs. Files get `_nocost` / `_index`.
14. Combined chain score (D142), laptop: `.venv\Scripts\python -m app.tools.mine --score --luck 20`
   (also with `--index` or `--itm N`). Fits one score from all chain signals on 2021 - Jun 2024
   and trades only the top 5/10/20% of slots; files `score_...`.
15. Real option spread (D143), server, any time: `sudo algo-tool spread_check` (or `--days 5`).
   Reads the per-second archive: the at-the-money call and put of the traded weekly every
   minute 09:30-15:00; prints the half-spread by day and time of day and the value to use.
   Then on the laptop: `.venv\Scripts\python -m app.tools.mine --score --half-spread <value>
   --luck 20` (files get `_hs<value>`). The default (config) is 0.5 points per side.
16. Chain score paper strategies (D144): `chain_score_ce` (1 lot) and the pair
   `chain_score_2lot_book` + `chain_score_2lot_trail` (switch both on for 2 lots) need the
   study's model. Any `mine --score` run on the laptop writes `reports\miner\score_model.json`
   (fitted on 2021 - Jun 2024 only, so every run writes the same model); attach it in the
   chat, it is committed as `config/models/chain_score.json`, then run `update.sh`. Without
   it these strategies stay silent (the engine log says so once). Each trade records the
   score, the cut-off, its tags and the model's hash.
17. The 5-year Lab on the laptop (D145), all strategies (154 with the 7 chain ones):
   once, on the server outside market hours: `sudo algo-tool vix_import` (India VIX days
   before Nov 2022, checked against Fyers first; it refreshes the nightly copy). Then on the
   laptop: `deploy\windows_research_nightly.bat && .venv\Scripts\python -m app.tools.lab run
   --ids all --from 2021-11-17 --half-spread 0.28 --unseen-from 2025-07-01` (about an hour; `--ids chain` for the
   chain strategies only). Results: the laptop app's Backtest tab and
   `reports\lab\lab_..._hs0.28_....xlsx`; its "Data" sheet says what the run had (futures
   volume vs the options' stand-in, VIX days, expiry days with next week's prices).

18. Your own strategies STR_P01-P04, P09 (D150), laptop: `.venv\Scripts\python -m app.tools.lab
    run --ids custom --from 2021-11-17 --half-spread 0.28 --unseen-from 2025-07-01` (each at
    1:2 to 1:5; the `custom` lines at the end list them).

19. Weekday study (D152, D153), laptop: once `.venv\Scripts\python -m app.tools.day0_import
    --next-week` (next week's real prices, a few GB downloaded), then `.venv\Scripts\python
    -m app.tools.daycycle --ids all --half-spread 0.28`: per strategy, current vs next week,
    Mon-Fri, calls vs puts, Thursday- and Tuesday-expiry periods apart. Add `--complete-only`
    for complete-data days and same-trade current-vs-next numbers only (D155); its
    "Complete data" sheet lists the complete date ranges.
20. Next week's options from now on (D154), server, automatic at 16:05 on weekdays. To fill
    the last two weeks at once (after 15:45): `sudo algo-tool nextweek_record`;
    `sudo algo-tool nextweek_record --status` lists the stored days.

## 3.11 The app on your phone and laptop (D120)

One address for everything, live during market hours and history/Lab/journal at any time:
1. On the server, once: `sudo bash /home/algo/trading-bot/deploy/linux_app_address.sh`
   (prints `https://algo-server.<your-tailnet>.ts.net`).
2. Android: Tailscale app, logged in to the same account. Android Settings -> Network ->
   VPN -> Tailscale (gear) -> **Always-on VPN** ON (leave "Block connections without VPN"
   OFF). Then Chrome -> the address -> log in -> menu -> **Install app**.
3. Windows laptop: Tailscale for Windows (starts with Windows). Chrome or Edge -> the
   address -> log in -> install icon in the address bar.
4. Updates: nothing to do; after `update.sh` the app loads the new version when opened.

## 3.12 The Windows laptop for heavy research (D121)

1. Server, once: `sudo algo-tool sync_token`. It prints a key ONCE: keep it on screen for
   step 3, never paste it into a chat or file.
2. Laptop: install Python 3.12, Git and Tailscale (same account), clone the repository.
3. Laptop, in the repository folder: `deploy\windows_research_setup.bat`. It asks for the
   server's app address (`sudo bash deploy/linux_app_address.sh` prints it) and the key
   (hidden), downloads the data (a few GB the first time) and starts the Lab.
4. Use http://localhost:8601 on the laptop for long backtests (they start at once there).
   Every night at 20:30 the laptop updates its code and data by itself (only what
   changed) and sends its Lab reports to the server, where the phone app shows them.

## 3.13 Going live with real money (D149)

Real orders go only to the strategies in `modes.live_strategies` (config/default.yaml),
1 lot each, through the REAL book's own limits (`risk_real`: ₹50,000 capital, ₹4,000 risk a
trade, at most 2 open, 4 trades a day, ₹5,000 a day, and a **total stop of ₹10,000**: once
real trading has lost that much in all, no new real entries until you review and type
`RESET BREAKERS <date>` on the dashboard; that gives a fresh ₹10,000). Paper keeps running
for every strategy as before. `modes.live_sides` limits a live strategy's real money to
one side (D156): ema200_reversal_1m_avg3 and supertrend_7_3_15m take calls with real money;
their put signals open on the PAPER book (the journal says "paper only (modes.live_sides)").

Once, after 15:45 (or before 08:30), on the server:

    sudo algo-tool golive             # the checklist: what is still missing
    sudo algo-tool golive --enable    # per strategy: type the gate override phrase it shows

Every trading day: Flattrade logs in by itself at 07:00; when the arming summary arrives
in Telegram, send `/arm` and the 4-digit code back. Without it the day stays paper. A
restart always comes back unarmed.

The first real session: watch it yourself (Flattrade app open). Stop at any time:
`/disarm` or `/ceiling PAPER` (at once), `/flatten` (closes everything), or after hours
`sudo algo-tool golive --disable` (all back to PAPER).

Each evening compare the real fills with paper: the journal shows both books. Its "Order timing"
table (D160) shows, per order, how fast the broker answered the send (ms), when the fill
was first seen (s, an upper bound: the order book is read about once a second) and how
often the entry was repriced; Telegram's journal message carries the real orders' medians.

## 4. Start, stop, update

- Status: `systemctl status algo-engine algo-watchdog`
- Logs: `journalctl -u algo-engine -f` (and `logs/` in the repo folder)
- Stop for the day: `sudo systemctl stop algo-engine` (open positions keep their
  broker-side stops; restart reconciles them)
- Start now: `sudo systemctl start algo-engine`
- **Update** (after a PR is merged), after 15:45 with the engine stopped:
  `sudo bash /home/algo/trading-bot/deploy/update.sh` — pulls, installs, **runs the tests, and only if they pass**
  migrates the database and refreshes the services. If a test fails it puts the previous
  code back. It refuses to run 08:30–15:45 on weekdays (except NSE holidays listed in
  `config/calendar/nse_<year>.yaml`) or while the engine is running.

---

## 5. Emergency

In order of preference:
1. **Dashboard:** type `FLATTEN`, press **EMERGENCY FLATTEN ALL**.
2. **Telegram:** `/flatten`, then reply `FLATTEN` within 60 s. Works even if the engine
   hangs: the watchdog stops it and closes the books itself.
3. **Server CLI:** `sudo systemctl stop algo-engine` then
   `sudo algo-tool flatten --confirm FLATTEN`
4. **Broker app** (Flattrade / Fyers): exit by hand. Always possible, always last.

**After a crash:** just start the engine again. On start it compares the broker's
positions and orders with its records, resumes what it knows, protects or flattens
anything without a stop (critical alert), and books anything that was sold while it was
down (critical alert asks you to check the broker's trade book).

---

## 6. What each critical alert means

| Alert | Meaning | Do |
|---|---|---|
| breaker: day/week/month loss, trades/day, consecutive losses | that book stops taking entries until the period ends | nothing; a manual reset needs the typed phrase and is a rule override |
| no protective stop … flattening | a stop could not be placed in time; the engine is exiting | check the position is gone |
| stop gapped and still unfilled | the price jumped through the stop; it is being chased | watch; exit by hand if it persists |
| UNMANAGED / held with no working stop after restart | found a position without a stop | it is protected or flattened (config); check the broker app |
| sold while the engine was down | a position closed while it was off | compare the booked price with the broker's trade book |
| order(s) from another instance | another engine is trading this account | **stop the other one now** (section 8) |
| LIVE lost mid-session | static IP / token / execution broker failed | no new LIVE entries; open positions keep their stops; fix and restart tomorrow |
| execution broker session expired | the broker logged us out | same as above; log in again tomorrow after 06:00 |
| ENGINE HEARTBEAT LOST | the engine stopped answering | `/flatten` if positions are open; check `journalctl -u algo-engine` |
| timer step … failed | a part of the engine failed, the rest continues | read the log; tell me the message |
| clock drift … entries blocked | the clock is off by more than 0.5 s | `chronyc tracking`; it usually fixes itself |

---

## 7. Backups and restore

What is copied where (D161):

| What | Where |
|---|---|
| Code | GitHub, every change |
| Trading database | the server, each evening, checked: `data/backups/` (last 3) |
| The same, off the server | the laptop's nightly sync pulls the newest into `data\platform.db` |
| Dated essentials (strategies and settings, gate reports, signals, positions, orders, fills, trades, risk state, event log, journals; no candles) | the laptop's nightly job: `platform-essentials-<date>.db.gz` in `ALGO_BACKUP_DIR` (last 14, a few MB each) |
| 5-year option history, per-second recordings | the laptop (sync) |
| Keys and passwords | **never in a backup**: keep them in a password manager |

Put `ALGO_BACKUP_DIR=C:\Users\<you>\OneDrive\AlgoBackups` (or a Google Drive folder) in
the laptop's `.env`: the copies then also land in the cloud, a second place off the server.
Optional third layer: Lightsail automatic daily snapshots of the whole server (Lightsail
console, Snapshots tab; about $0.05 per GB a month). Restoring a snapshot makes a NEW
instance; the static IP must then be moved to it (ask first: CLAUDE.md).

Keep these in the password manager: Fyers app id and secret, Flattrade user id, API key
and secret, Flattrade password, the authenticator (TOTP) secret, the vault passphrase, the
Telegram bot token, the dashboard password, the laptop sync key.

**Same server, damaged database:** `sudo systemctl stop algo-engine algo-watchdog`, copy
the newest `data/backups/platform-*.db` over `/home/algo/trading-bot/data/platform.db`,
`sudo algo-tool init_db`, start again.

**New server (or the old one lost):**
1. Make sure the old server's engine is stopped (two hosts must never trade one account).
2. New Ubuntu server in Mumbai: clone the repository and `sudo bash deploy/linux_setup.sh`
   (section 2).
3. Copy the newest `platform-essentials-<date>.db.gz` from the laptop / OneDrive to the
   server (`scp`), then `sudo bash deploy/linux_restore.sh <that file>`. It refuses during
   market hours or while the engine runs, checks the file before changing anything and
   keeps any existing database as `platform.db.before-restore-<time>`.
4. Keys: `sudo algo-tool configure_host`, `sudo algo-tool configure_host --flattrade`;
   logins: `sudo algo-tool autologin setup flattrade` (and fyers if used).
5. **New public IP:** register it with Flattrade (and Fyers) and set
   `registered_static_ip` in `config/host.yaml` (with `instance_role: execution`).
6. Market history: `sudo algo-tool backfill --from <date>` (candles are not in backups).
7. Real money: `sudo algo-tool golive`, then `--enable` after 15:45; `/arm` next morning.
8. Laptop: `sudo algo-tool sync_token` on the new server and type the key on the laptop.

The same file restores on a laptop: `python -m app.tools.restore_db <file>`, then
`python -m app.tools.init_db`.

---

## 8. Moving between hosts (laptop ↔ server ↔ another VPS)

**Two execution instances must never run on one account at the same time.** Each would
place and manage orders the other doesn't know about (the foreign-order scan stops new
entries if it sees them, but by then both may hold positions).

1. Stop both: on the old host stop the engine (Windows: close the window).
2. Copy `data/platform.db`, `data/paper/`, `data/vault.json` and `.env` to the new host.
3. New host `config/host.yaml`: its own `host_label`; `instance_role: execution` there and
   `research` on the old one; `registered_static_ip` = the new IP (and register that IP
   with both brokers, section 2).
4. Start the new host. Keep the old one on `research` (it can still record and backtest).

---

## 9. The Windows PC (research / paper)

- Setup: `deploy\windows_setup.bat` (needs Python 3.12). Update: `deploy\windows_update.bat`.
- Each trading day: `deploy\windows_start.bat` (same as `windows_trade.bat`), around 08:55.
- Power: Settings → System → Power → **Sleep: Never** while plugged in, during market
  hours at least. A sleeping PC stops the engine; positions keep their stops.
- Optional autostart: `deploy\windows_schedule.bat` (Task Scheduler, weekdays 08:50; it
  still asks for your passphrase).
- The PC has no static IP, so it is a `research` instance: paper trading only.

## 10. Claude review when Codex is out of reviews (D163)

`.github/workflows/claude-review.yml` reviews a pull request with Claude when the Codex bot
posts its "usage limits" notice on it. It never blocks a merge. It runs on your Claude
subscription (Pro is enough; it uses your plan's limits, no extra bill). One-time setup
(yours; never paste the token in a chat):

1. On the laptop, in a terminal: `claude setup-token`. Sign in when the browser opens; it
   prints a token valid for one year (copy it at once, it is shown only then).
2. GitHub → this repository → Settings → Secrets and variables → Actions → New repository
   secret: name `CLAUDE_CODE_OAUTH_TOKEN`, value = the token.
3. Calendar reminder for 11 months later: repeat steps 1-2.
4. If the workflow was switched off (December 2026, no subscription): GitHub -> Actions ->
   Claude review -> Enable workflow, after steps 1-2.

Reviews use Sonnet (latest), at most 25 turns, to keep the plan's limits for your own work.

The Claude GitHub App must stay installed on this repository (github.com/apps/claude; it
already is, it is how Claude sessions reach GitHub): the action gets its token from it.
Without the secret the job skips itself; a PR already reviewed at the same commit is not
reviewed (or billed) again. To review any PR by hand: Actions → Claude review →
Run workflow → PR number.

## 11. Gemini review when Codex is out of reviews (D167)

`.github/workflows/gemini-review.yml` reviews a pull request with Gemini when the Codex bot
posts its "usage limits" notice on it, and posts one comment. It never blocks a merge.
One-time setup (yours; never paste the key in a chat):

1. aistudio.google.com → Get API key → Create API key (free tier).
2. GitHub → this repository → Settings → Secrets and variables → Actions → New repository
   secret: name `GEMINI_API_KEY`, value = the key.

Without the secret the job skips itself. A commit already reviewed is not reviewed again. The
free tier allows about 20 model requests a day (resets at midnight US Pacific, ~13:30 IST);
a review uses 2-4, so about five reviews a day fit.
To review any PR by hand: Actions → Gemini review → Run workflow → PR number. On the free
tier Google may use what is sent (the PR's code) to improve its products; no secrets are
in the repository.

## 12. Filling data gaps from Fyers (D169)

Once a day, after the Fyers login (Telegram link), on the server:

    sudo algo-tool fyers_fill

It uses that day's 10 Fyers expired-data requests: NIFTY futures 1-minute candles first
(volume before Dec 2025), then the option history's missing days. Each run prints what is
left; run it daily until it says "nothing left" (about a week). See the plan without using
any requests: `sudo algo-tool fyers_fill --plan`. The laptop gets the new data with its
nightly sync; re-run Lab or studies there afterwards.

## 13. Urgent alerts ring your phone (D172)

Urgent alerts also come as a **Telegram voice call** that reads the alert aloud, through
CallMeBot (a free outside service, not Telegram's own; only the alert text is sent). The
calls happen on trading days 08:30-15:45 IST, at most one per 10 minutes, for:
- the engine's heartbeat lost during market hours, or the engine not started / waiting
  for the day's login;
- every critical alert (real-money order problems, invariant breaches, reconcile
  mismatches, risk breakers, engine errors, static-IP check), except server-load ones.
Everything else stays a normal message. One-time setup:

1. Telegram on your phone: open @CallMeBot_txtbot and send `/start`. Telegram → Settings →
   Privacy and Security → Calls: allow calls from everybody (or add CallMeBot as an
   exception). Make sure Telegram calls are not blocked by Do Not Disturb.
2. On the server, after 15:45 (put your own Telegram username after the `=`):

       echo 'ALGO_CALLMEBOT_USER=@your_username' | sudo tee -a /home/algo/trading-bot/.env
       sudo systemctl restart algo-watchdog
       sudo algo-tool call_test

   Your Telegram should ring. If it does not: repeat step 1, then run `call_test` again.

### Loud alert messages (phone setting, no code)
Telegram → open the bot's chat → tap its name → Notifications → Customise: pick an alarm
sound, set importance to Urgent/High and turn on "Override Do Not Disturb" (Android:
Settings → Apps → Telegram → Notifications → that chat's channel → allow it to override Do
Not Disturb). Every message from the bot then sounds even in silent mode.

