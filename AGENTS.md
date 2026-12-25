# AGENTS.md — rules for any AI coding agent on this repository

Read this first, then @CLAUDE.md (AWS safety rules, binding here too). Also binding:
@docs/ARCHITECTURE.md (invariants), @docs/DECISIONS.md (every decision, D1–D173; add
yours as the next number) and @docs/RUNBOOK.md (how the server is run).

## What this is

A live NSE NIFTY options-buying platform: paper and real books, Flattrade orders, Fyers and
Flattrade market data, a web app, a Telegram bot, a research Lab and studies.
- **Server:** AWS Lightsail `algo-server` (Mumbai, 1 GB RAM, static IP registered with
  Flattrade), repo at `/home/algo/trading-bot`, tools run as `sudo algo-tool <tool>`. It
  trades real money: the engine starts 08:50 IST on weekdays; Flattrade logs in by itself
  at 07:00; the trader sends `/arm` in Telegram each day before real orders are allowed.
- **Laptop (Windows):** research only (5-year data, `python -m app.tools.lab`,
  `python -m app.tools.mine`), synced nightly by `deploy\windows_research_nightly.bat`.

## Never

- Place a real order, or call a live broker endpoint, from development or tests: use
  recorded fixtures, mocks or the paper broker only.
- Send market orders; put AI in the order path (ARCHITECTURE invariant 9); weaken a risk
  limit, the daily arming, the kill switch or a gate without the trader's explicit ask.
- Print, log, commit or paste secrets (`.env`, vault, tokens, keys) anywhere, including chat.
- Touch the Lightsail instance, its static IP or its firewall (CLAUDE.md), or anything that
  costs money, without the trader's explicit "yes".
- Skip, disable or weaken a test to get green; force-push; rewrite published history.

## Working rules

- Branch from `main`, small focused commits, open a pull request, merge only when CI
  (`.github/workflows/ci.yml`) is green. Record each real decision in `docs/DECISIONS.md`.
- Before pushing: `ruff format app tests`, `ruff check app tests`, `mypy`, and
  `pytest -q tests` (install once: `pip install -e .[dev]`). All must pass. On the Windows
  laptop prefix each with `.venv\Scripts\python -m` (e.g.
  `.venv\Scripts\python -m pytest -q tests`); the whole suite passes there too.
- Git and pull requests (you do all of it; the trader does not): new branch from an
  up-to-date `main`, commit, push, `gh pr create --fill --base main`, then
  `gh pr checks --watch`. When every check passes: `gh pr merge --squash --delete-branch`,
  `git checkout main`, `git pull`. Never merge a red check. Then read Codex's comments
  (`gh pr view --comments`) and fix real findings in a follow-up PR. Stop and ask the
  trader before merging anything that changes real money: `modes.live_strategies`,
  `risk_real`, risk limits, arming, gates, the order path or broker adapters.
- Tests must not read the host's config: `tests/conftest.py` points `ALGO_HOST_CONFIG` at a
  missing file. Keep it that way.
- Logging goes through `app.core.logsetup.setup_logging`.
- Research results must be free of look-ahead and use real option prices and costs
  (half-spread 0.28, `config/charges.yaml`); a setup counts only if it beats the luck check.
- Server updates: the trader runs `sudo bash /home/algo/trading-bot/deploy/update.sh`. It
  refuses 08:30–15:45 IST on weekdays (NSE holidays excepted) and while the engine runs, runs the full test suite
  and rolls back on any failure. Never ask for it during market hours.
- After merging, tell the trader exactly which command to run where (server or laptop).

## How the trader wants replies

Short and pointed: what you did, what they should do next, with the exact command in its
own code block. No repetition, no padding. Ask a clarifying question when the request is
genuinely ambiguous; otherwise decide, and push back when a better way exists. The trader
writes in English, Bengali or a mix; reply in English unless asked otherwise.

## Reminders for the trader (say these at the start of a session until done)

- **Daily data fill (started 2026-12-25, about 7 runs):** each day, after the Fyers login
  (Telegram link), the trader runs `sudo algo-tool fyers_fill` on the server and pastes the
  output. Remind them until a run prints "nothing left"; then remove this item. The laptop
  needs nothing: `deploy\windows_research_nightly.bat` runs as before and its nightly sync
  brings the new data; afterwards offer to re-run the Lab/studies on it.
- **Urgent calls (D172), once:** after the next `update.sh`, the trader adds
  `ALGO_CALLMEBOT_USER=@username` to the server's `.env`, restarts `algo-watchdog` and runs
  `sudo algo-tool call_test` (RUNBOOK section 13). Remind until a test call has rung.
- **Every December:** next year's NSE holiday file `config/calendar/nse_<year>.yaml` (see
  `config/calendar/README.md`); without a verified file the engine opens no new trades in
  the new year. 2027 is done (D170); remind about 2028 in December 2027.

## State on 2026-12-24

- Real money: `chain_score_ce`, `chain_skew_cwrite_ce`, `ema200_reversal_1m_avg3`,
  `supertrend_7_3_15m` (gates overridden by the trader; the last two calls only, D156),
  1 lot, Rs 50k book, Rs 10k total stop. Everything else is paper.
- Closed research lines: 1-minute scalping (D162), weekday effects (D153/D155).
- Server updated on 2026-12-24 to `d3ab0a6`, which includes the RAM fix (D165/D166).
  multipathd and fwupd are off. Engine off: 484 MB available, 74 MB swap. Still to check:
  `free -m` during market hours on Mon 2026-12-28 (next trading day after the 25 Dec holiday). Before the fix it showed 86 MB available
  and 497 MB swap. About 200 MB or more available with swap under ~200 MB means it worked.
- `.github/workflows/claude-review.yml` (Claude review when Codex is at its limit) is
  switched off on GitHub (Actions -> Claude review -> disabled) while the trader has no
  Claude subscription, and its `CLAUDE_CODE_OAUTH_TOKEN` secret is deleted. To turn it back
  on: new token saved as that secret (RUNBOOK section 10), then enable the workflow.
- `.github/workflows/gemini-review.yml` (D167) reviews PRs with Gemini when Codex is at its
  limit and posts one comment; it needs the `GEMINI_API_KEY` secret (RUNBOOK section 11).
  Treat its findings like Codex's: verify, fix real ones in a follow-up PR.
