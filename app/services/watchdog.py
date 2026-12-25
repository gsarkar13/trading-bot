"""Watchdog (brief section 13.2): a small separate process that

* owns Telegram polling and relays the engine's alerts from `event_log`
* watches the engine heartbeat (`instances.last_seen_at`) and alerts when it stops
* sends the 08:45 login reminder on trading days
* on /flatten: asks the engine first; if the engine doesn't answer, stops the engine
  process (PID from its lock file) and runs the standalone flatten tool itself

  python -m app.services.watchdog
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import logging
import os
import signal
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from app.config.schema import PlatformConfig
from app.core.timeutil import IST, to_ist
from app.db.models import EventLog, Instance, LoginSession
from app.engine.instance import AlreadyRunning, InstanceLock
from app.telegram.bot import Bot, Sender
from app.telegram.link import EngineDown, EngineLink, EngineRefused
from app.tools.flatten import FlattenReport, QuoteFn, flatten_paper_books

log = logging.getLogger("watchdog")
ICON = {"critical": "🔴", "warn": "🟠", "info": "🔵"}


def default_kill(pid: int) -> None:  # pragma: no cover - real processes
    os.kill(pid, signal.SIGTERM)


class Watchdog:
    def __init__(
        self,
        cfg: PlatformConfig,
        db: Engine,
        sender: Sender,
        link: EngineLink,
        now: Callable[[], dt.datetime],
        lock_path: Path,
        paper_dir: Path,
        quote: QuoteFn,
        is_trading_day: Callable[[dt.date], bool] = lambda d: d.weekday() < 5,
        kill: Callable[[int], None] = default_kill,
        flatten_offline: Callable[..., Awaitable[list[FlattenReport]]] = flatten_paper_books,
        login_link: Callable[[], str | None] = lambda: None,
        finish_login: Callable[[str], Awaitable[str]] | None = None,
        other_data_login: Callable[[], bool] | None = None,
        monitor: Any = None,
        calendar_dir: Path | None = None,
        caller: Callable[[str], str] | None = None,
    ) -> None:
        self.cfg, self.db, self.link, self.now = cfg, db, link, now
        # a data login that is not a Fyers link login, e.g. Flattrade's 07:00 one (D102)
        self.other_data_login = other_data_login
        self.lock_path, self.paper_dir, self.quote = lock_path, paper_dir, quote
        self.is_trading_day, self.kill, self.flatten_offline = is_trading_day, kill, flatten_offline
        self.bot = Bot(
            cfg.telegram.owner_chat_id,
            sender,
            link,
            now,
            self.emergency_flatten,
            login_link,
            finish_login,
        )
        with Session(db) as s:
            self.last_event_id = int(s.scalar(select(func.max(EventLog.id))) or 0)
        self.heartbeat_alerted = False
        self.waiting_login = False  # the engine hasn't started today and no data login yet
        self.login_seen_at: dt.datetime | None = None
        self.reminded_on: dt.date | None = None
        # automatic restarts are off (D82): say once a day when one is needed
        self.reboot_flag = Path("/run/reboot-required")
        self.reboot_noticed_on: dt.date | None = None
        # server health (D115): CPU/RAM/disk/network alerts, archive pause and trimming
        self.monitor = monitor
        self.monitor_due = 0.0
        # NSE holiday notices (D170): the evening before and on the morning
        self.calendar_dir = calendar_dir
        self.holiday_eve_on: dt.date | None = None
        self.holiday_day_on: dt.date | None = None
        # urgent alerts also ring the trader (D172)
        self.caller = caller
        self.last_call: dt.datetime | None = None

    # ------------------------------------------------------------ alerts out
    def _wanted(self, e: EventLog) -> bool:
        if e.severity in ("critical", "warn"):
            return True
        if e.category in ("SEMI", "CHECK", "JOURNAL", "AI", "SERVER"):  # D90/112/114/115
            return True
        if e.category == "LOGIN" and e.message.startswith("market data from"):
            return True  # once a day: which broker serves the data (D104)
        if e.category == "TRADE":
            # the book travels with the message (D111); older messages start with it
            book = str((e.data or {}).get("book") or e.message.split(" ", 1)[0].rstrip(":"))
            if book.startswith("SHADOW:") or book == "TEST":  # TEST: the test pilot (D89)
                return False
            return not (self.cfg.telegram.mute_paper_trade_alerts and book.startswith("PAPER"))
        return False

    async def relay_alerts(self) -> int:
        with Session(self.db) as s:
            rows = list(
                s.scalars(
                    select(EventLog)
                    .where(EventLog.id > self.last_event_id)
                    .order_by(EventLog.id)
                    .limit(50)
                )
            )
        n = 0
        urgent: list[str] = []
        for e in rows:
            self.last_event_id = e.id
            if (
                e.severity == "critical"
                and e.category not in self.cfg.telegram.call.skip_categories
            ):
                urgent.append(f"{e.category}: {e.message}")
            if self._wanted(e):
                if e.category in ("JOURNAL", "AI") or (
                    e.category == "TRADE" and (e.data or {}).get("event")
                ):
                    await self.bot.say(e.message)  # carries its own icon and layout (D111)
                else:
                    await self.bot.say(f"{ICON.get(e.severity, '')} {e.category}: {e.message}")
                n += 1
        if urgent:
            more = f" And {len(urgent) - 1} more." if len(urgent) > 1 else ""
            await self.ring(urgent[0] + more)
        return n

    async def ring(self, text: str) -> bool:
        """Call the trader for an urgent alert: on trading days inside the call window,
        at most once per `min_gap_s`. The Telegram message is sent either way."""
        c = self.cfg.telegram.call
        if self.caller is None or not c.enabled:
            return False
        now = self.now()
        t = to_ist(now)
        if not (self.is_trading_day(t.date()) and c.start <= t.time() <= c.stop):
            return False
        if self.last_call is not None and (now - self.last_call).total_seconds() < c.min_gap_s:
            return False
        self.last_call = now
        try:
            await asyncio.to_thread(self.caller, "Urgent trading alert. " + text)
        except Exception:
            log.exception("urgent call failed")
            return False
        return True

    # ------------------------------------------------------------ heartbeat
    def _session(self, now: dt.datetime) -> bool:
        t = to_ist(now)
        r = self.cfg.recorder
        return self.is_trading_day(t.date()) and r.start <= t.time() <= r.stop

    async def check_heartbeat(self) -> None:
        now = self.now()
        if not self._session(now):
            return
        with Session(self.db) as s:
            row = s.get(Instance, self.cfg.instance.instance_id)
        seen = row.last_seen_at if row else None
        if seen is not None and seen.tzinfo is None:
            seen = seen.replace(tzinfo=dt.UTC)
        limit = self.cfg.telegram.engine_heartbeat_timeout_s
        stale = seen is None or (now - seen).total_seconds() > limit
        started_today = seen is not None and to_ist(seen).date() == to_ist(now).date()
        if stale and not self.heartbeat_alerted:
            self.heartbeat_alerted = True
            if not started_today and not self._has_data_login(now):
                # not a crash: the engine exits until today's login exists, then
                # systemd starts it again (it retries every few seconds)
                self.waiting_login, self.login_seen_at = True, None
                await self.bot.say(
                    "⏳ The engine is waiting for today's data login: Flattrade's automatic "
                    "login failed, so tap the Fyers login link (or send /login), log in, and "
                    "paste the address you land on here. It starts by itself within a minute."
                )
                await self.ring("The engine is waiting for today's login. Open Telegram.")
                return
            if not started_today:  # logged in, but it never started (D104)
                await self.bot.say(
                    "🔴 The engine has not started today although the data login is done. "
                    "Start it: sudo systemctl start algo-engine"
                )
                await self.ring("The engine has not started today. Open Telegram.")
                return
            age = "never" if seen is None else f"{(now - seen).total_seconds():.0f}s ago"
            await self.bot.say(
                f"🔴 ENGINE HEARTBEAT LOST (last {age}). Positions keep their "
                "broker-side stops. /flatten works from here."
            )
            await self.ring("Engine heartbeat lost. Open Telegram; flatten works from there.")
        elif stale and self.waiting_login and self._has_data_login(now):
            # logged in: give the engine time to start, then say so if it didn't
            if self.login_seen_at is None:
                self.login_seen_at = now
            elif (now - self.login_seen_at).total_seconds() > 180:
                self.waiting_login = False
                await self.bot.say(
                    "🔴 The engine did not start within 3 minutes of the login. "
                    "Check: sudo systemctl status algo-engine"
                )
        elif not stale and self.heartbeat_alerted:
            self.heartbeat_alerted = False
            msg = "🔵 Engine is running." if self.waiting_login else "🔵 Engine heartbeat is back."
            self.waiting_login = False
            await self.bot.say(msg)

    def _has_data_login(self, now: dt.datetime) -> bool:
        if self.other_data_login is not None:
            try:
                if self.other_data_login():
                    return True
            except Exception:
                log.exception("data-login check failed")
        with Session(self.db) as s:
            row = s.scalar(
                select(LoginSession.id)
                .where(
                    LoginSession.provider == "fyers",
                    LoginSession.purpose == "data",
                    LoginSession.instance_id == self.cfg.instance.instance_id,
                    LoginSession.status == "VALID",
                    LoginSession.expires_at > now,
                )
                .limit(1)
            )
        return row is not None

    async def login_reminder(self) -> None:
        t = to_ist(self.now())
        if (
            self.is_trading_day(t.date())
            and self.reminded_on != t.date()
            and t.time() >= self.cfg.telegram.login_reminder
            and t.hour < 15
        ):
            self.reminded_on = t.date()
            if self._has_data_login(self.now()):
                return  # the automatic login (D84) already did it today
            url = self.bot.login_link()
            await self.bot.say(
                "Good morning. Daily login: "
                + (url or "run the login tool")
                + "\nPaste the address you land on here. Without it the "
                "engine runs PAPER only once the data login is done."
            )

    async def holiday_notices(self) -> None:
        if self.calendar_dir is None:
            return
        from app.core import nse_calendar as cal

        t = to_ist(self.now())
        d = t.date()
        if self.holiday_day_on != d and t.time() >= self.cfg.telegram.login_reminder:
            self.holiday_day_on = d
            text = cal.day_notice(self.calendar_dir, d)
            if text:
                await self.bot.say(text)
        if self.holiday_eve_on != d and t.time() >= self.cfg.telegram.holiday_notice:
            self.holiday_eve_on = d
            text = cal.eve_notice(self.calendar_dir, d)
            if text:
                await self.bot.say(text)

    # ------------------------------------------------------------ emergency flatten
    async def emergency_flatten(self) -> str:
        try:
            r = await self.link.post("/api/flatten", {"phrase": "FLATTEN"})
            return (
                f"🔴 FLATTEN sent by the engine for {r['positions']} position(s). "
                "Watch for the closes."
            )
        except EngineRefused as e:
            return f"Engine refused flatten: {e}"
        except EngineDown as e:
            log.critical("engine not answering (%s): stopping it and flattening directly", e)
        pid = self._engine_pid()
        if pid is not None:
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                self.kill(pid)
        lock = InstanceLock(self.lock_path)
        for _ in range(20):
            try:
                lock.acquire()
                break
            except AlreadyRunning:
                await asyncio.sleep(0.5)
        else:
            return (
                "🔴 Engine hung and could not be stopped. EXIT EVERY POSITION BY HAND in "
                "the broker app now."
            )
        try:
            reps = await self.flatten_offline(
                self.paper_dir,
                self.db,
                self.cfg.instance.instance_id,
                to_ist(self.now()).date(),
                self.quote,
                self.now,
            )
        finally:
            lock.release()
        lines = [ln for r in reps for ln in r.lines()] or ["no books found"]
        head = "🔴 Engine was hung: stopped it and flattened directly."
        if any(r.still_open for r in reps):
            head += " SOME POSITIONS ARE STILL OPEN: exit them by hand."
        return head + "\n" + "\n".join(lines)

    def _engine_pid(self) -> int | None:
        for f in (self.lock_path.with_suffix(".pid"), self.lock_path):
            try:
                return int(f.read_text(encoding="utf-8").strip().splitlines()[0])
            except (OSError, ValueError, IndexError):
                continue
        return None

    # ------------------------------------------------------------ loop
    async def reboot_notice(self) -> None:
        """Once a day after the close: security updates are waiting for a restart
        (automatic restarts are off, D82, because a restart locks the vault)."""
        t = to_ist(self.now())
        if self.reboot_noticed_on == t.date() or t.time() < dt.time(15, 45):
            return
        if not self.reboot_flag.exists():
            return
        self.reboot_noticed_on = t.date()
        pkgs = self.reboot_flag.with_suffix(".pkgs")
        names: list[str] = []
        with contextlib.suppress(OSError):
            names = sorted(set(pkgs.read_text().split()))[:6] if pkgs.exists() else []
        await self.bot.say(
            "Security updates are installed and wait for a server restart"
            + (f" ({', '.join(names)})" if names else "")
            + ". Restart when no trading is planned (evening or weekend):\n"
            "  sudo reboot\nIt unlocks by itself if you ran sudo algo-unlock --remember; "
            "otherwise, after a minute:\n  sudo algo-unlock"
        )

    async def server_check(self) -> None:
        if self.monitor is None:
            return
        t = self.now().timestamp()
        if t < self.monitor_due:
            return
        self.monitor_due = t + self.cfg.server.sample_s
        await asyncio.to_thread(self.monitor.step)

    async def tick(self) -> None:
        for step in (
            self.server_check,
            self.relay_alerts,
            self.check_heartbeat,
            self.login_reminder,
            self.holiday_notices,
            self.reboot_notice,
        ):
            try:
                await step()
            except Exception:
                log.exception("watchdog step %s failed", step.__name__)


async def _poll(wd: Watchdog, tg: object) -> None:  # pragma: no cover - network
    from app.telegram.api import TelegramApi, TelegramError

    assert isinstance(tg, TelegramApi)
    offset: int | None = None
    while True:
        try:
            for u in await tg.get_updates(offset):
                offset = int(u["update_id"]) + 1  # confirmed even if handling fails
                try:
                    await wd.bot.handle(u)
                except Exception:  # one odd message must never stop /flatten (inv 11)
                    log.exception("could not handle a Telegram update")
        except TelegramError as e:
            log.warning("telegram: %s", e)
            await asyncio.sleep(5)
        except Exception:
            log.exception("telegram polling error")
            await asyncio.sleep(5)


async def _ticker(wd: Watchdog) -> None:  # pragma: no cover - loop
    while True:
        await wd.tick()
        await asyncio.sleep(2)


def _caller(cfg: PlatformConfig, sec: Any) -> Callable[[str], str] | None:
    """CallMeBot for urgent alerts, once ALGO_CALLMEBOT_USER is set in .env (D172)."""
    if sec.callmebot_user is None or not cfg.telegram.call.enabled:
        return None
    from app.telegram.caller import CallMeBot

    c = cfg.telegram.call
    return CallMeBot(sec.callmebot_user.get_secret_value(), c.lang, c.repeat)


def main() -> int:  # pragma: no cover - needs Telegram
    from app.config.loader import REPO_ROOT, load_config
    from app.config.secrets import Secrets
    from app.core.logsetup import setup_logging
    from app.db.session import make_engine
    from app.services.recorder import is_trading_day
    from app.telegram.api import TelegramApi
    from app.tools.flatten import _market_quote_fn

    setup_logging(Path("logs") / f"watchdog-{dt.datetime.now(IST):%Y%m%d}.log")
    cfg = load_config()
    sec = Secrets()
    if not cfg.telegram.enabled or sec.telegram_bot_token is None:
        log.error("Telegram is off: set telegram.enabled and ALGO_TELEGRAM_BOT_TOKEN")
        return 2
    db = make_engine(cfg.database.url, cfg.database.sqlite_busy_timeout_ms)
    tg = TelegramApi(sec.telegram_bot_token.get_secret_value())
    link = EngineLink(cfg.dashboard.port, Path("data") / "local_api.token")

    fns: list[object] = []  # built on the first /flatten, then reused (masters, login)

    async def quote(key):  # type: ignore[no-untyped-def]
        if not fns:
            fns.append(await asyncio.to_thread(_market_quote_fn, cfg))
        return await fns[0](key)  # type: ignore[operator]

    wd = Watchdog(
        cfg,
        db,
        tg,
        link,
        lambda: dt.datetime.now(dt.UTC),
        Path("data") / f"engine-{cfg.instance.instance_id}.lock",
        Path("data") / "paper",
        quote,
        is_trading_day=lambda d: is_trading_day(d, REPO_ROOT / "config" / "calendar")[0],
        login_link=_login_link_fn(sec),
        finish_login=_finish_login_fn(cfg, sec),
        flatten_offline=_offline_everything(cfg),
        other_data_login=_flattrade_data_login_fn(cfg, sec),
        monitor=_server_monitor(cfg, db),
        calendar_dir=REPO_ROOT / "config" / "calendar",
        caller=_caller(cfg, sec),
    )

    async def both() -> None:
        await asyncio.gather(_poll(wd, tg), _ticker(wd))

    asyncio.run(both())
    return 0


def _server_monitor(cfg: PlatformConfig, db: Engine) -> Any:  # pragma: no cover - /proc
    from app.engine.alerts import AlertBus
    from app.services.sysmon import ServerMonitor

    bus = AlertBus(db, "server", lambda: dt.datetime.now(dt.UTC))
    return ServerMonitor(
        cfg.server,
        cfg.archive,
        Path("data"),
        lambda level, msg: bus.emit(level, "SERVER", msg),  # type: ignore[arg-type]
        disk_path=Path("data"),
    )


def _offline_everything(cfg: PlatformConfig) -> Callable[..., Awaitable[list[FlattenReport]]]:
    # pragma: no cover - needs broker logins
    from app.tools.flatten import _live_for_flatten, flatten_everything

    async def run(
        paper_dir: Path,
        db: Engine,
        iid: str,
        today: dt.date,
        quote: QuoteFn,
        now: Callable[[], dt.datetime],
    ) -> list[FlattenReport]:
        live = await asyncio.to_thread(_live_for_flatten, cfg)
        return await flatten_everything(cfg, db, quote, now, today, live)

    return run


_LOGIN_STATE: dict[str, str] = {}


def _flattrade_data_login_fn(cfg: PlatformConfig, sec: object) -> Callable[[], bool] | None:
    # pragma: no cover - needs the vault
    """True when Flattrade serves market data (D102) and logged in today."""
    if "flattrade" not in cfg.routing.live_ticks:
        return None
    from app.adapters.fyers.session import open_vault
    from app.config.secrets import Secrets
    from app.tools.autologin import logged_in_today

    assert isinstance(sec, Secrets)

    def ok() -> bool:
        return logged_in_today("flattrade", open_vault(sec), dt.datetime.now(dt.UTC))

    return ok


def _login_link_fn(sec: object) -> Callable[[], str | None]:  # pragma: no cover
    from app.adapters.fyers import auth
    from app.config.secrets import Secrets

    assert isinstance(sec, Secrets)

    def link() -> str | None:
        if not (sec.fyers_app_id and sec.fyers_redirect_uri):
            return None
        from app.adapters.fyers import login_state

        # also written for the server's own redirect page (D87): one tap, no pasting
        _LOGIN_STATE["state"] = login_state.issue(dt.datetime.now(dt.UTC))
        links = "Fyers (data): " + auth.login_url(
            sec.fyers_app_id.get_secret_value(), sec.fyers_redirect_uri, _LOGIN_STATE["state"]
        )
        if sec.flattrade_api_key is not None:  # execution, only needed for LIVE
            from app.adapters.flattrade.auth import login_url as ft_url

            links += "\nFlattrade (execution): " + ft_url(sec.flattrade_api_key.get_secret_value())
        return links

    return link


def _finish_login_fn(cfg: PlatformConfig, sec: object) -> Callable[[str], Awaitable[str]]:
    # pragma: no cover - needs Fyers
    from app.config.secrets import Secrets
    from app.tools.login import finish_login

    assert isinstance(sec, Secrets)

    async def done(pasted: str) -> str:
        if "request_code=" in pasted:  # Flattrade (execution) login: must run on the server
            from app.adapters.fyers.session import open_vault
            from app.tools.login_flattrade import finish

            try:
                exp = await asyncio.to_thread(finish, pasted, sec, open_vault(sec))
            except Exception as e:
                return f"Flattrade login failed: {type(e).__name__}: {e}"
            return (
                f"Flattrade logged in until {to_ist(exp):%H:%M} IST. Restart the engine "
                "to use it (LIVE still needs a passed gate and arming)."
            )
        try:
            exp = await asyncio.to_thread(finish_login, cfg, sec, pasted, _LOGIN_STATE.get("state"))
        except Exception as e:
            return f"Login failed: {type(e).__name__}: {e}"
        return (
            f"Logged in. Token valid until {to_ist(exp):%H:%M} IST tomorrow. Restart the "
            "engine if it was waiting for the login."
        )

    return done


if __name__ == "__main__":
    sys.exit(main())
