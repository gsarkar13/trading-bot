"""Tell the owner on Telegram that the server restarted, and whether the vault is locked
(D82) or unlocked itself from the remembered passphrase (D83).

    python -m app.tools.boot_alert              # at boot (algo-boot-alert.service)
    python -m app.tools.boot_alert --reminder   # 08:20 on weekdays: only if still locked

Runs WITHOUT the vault: the bot token is in .env (as for the watchdog) and the chat id in
host.yaml. While the vault is locked the watchdog itself cannot start (its unit needs the
passphrase), so without this message a restart is silent until someone notices the bot
not answering. Sends text only; never reads or prints a secret's value.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import logging
import sys
from pathlib import Path

from app.core.timeutil import IST

log = logging.getLogger("boot_alert")
VAULT_ENV = Path("/run/algo/vault.env")


def message(now: dt.datetime, reminder: bool, trading_day: bool, locked: bool = True) -> str:
    t = now.astimezone(IST).strftime("%a %d %b %H:%M")
    if not locked:  # remembered passphrase (D83): it unlocked by itself
        return (
            f"🔄 The server restarted ({t} IST) and unlocked itself (remembered passphrase). "
            "The bot is back; on a trading day the engine starts by itself (or already did). "
            "To stop unlocking by itself: sudo algo-unlock --forget"
        )
    head = (
        f"🔒 Reminder ({t} IST): the vault is still LOCKED."
        if reminder
        else f"🔄 The server restarted ({t} IST). The vault is LOCKED."
    )
    today = (
        " Today is a trading day: the engine cannot start until you unlock." if trading_day else ""
    )
    return (
        f"{head} Nothing can log in or trade, and this bot cannot answer, until you run "
        f"on the server:\n  sudo algo-unlock\n(it asks for your vault passphrase; type it "
        f"there, never in chat). To have it unlock by itself after restarts: "
        f"sudo algo-unlock --remember{today}"
    )


def should_send(reminder: bool, locked: bool, trading_day: bool) -> bool:
    if reminder:  # the 08:20 reminder: only while still locked on a trading day
        return locked and trading_day
    return True  # a restart is always worth knowing about, locked or not


async def _send(token: str, chat: int, text: str) -> None:
    from app.telegram.api import TelegramApi

    tg = TelegramApi(token, timeout_s=20)
    try:
        for attempt in range(6):  # the network may come up a little after boot
            try:
                await tg.send(chat, text)
                return
            except Exception as e:
                log.warning("telegram send failed (%s), attempt %d", type(e).__name__, attempt + 1)
                await asyncio.sleep(10 * (attempt + 1))
        log.error("could not send the restart alert")
    finally:
        await tg.close()


def main(argv: list[str] | None = None) -> int:
    from app.config.loader import REPO_ROOT, load_config
    from app.config.secrets import Secrets
    from app.core.logsetup import setup_logging
    from app.services.recorder import is_trading_day

    setup_logging(None)  # redacted; HTTP libraries quiet (the bot token is in Telegram URLs)
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--reminder", action="store_true", help="only if the vault is still locked")
    a = ap.parse_args(argv)
    cfg = load_config()
    sec = Secrets()
    chat = cfg.telegram.owner_chat_id
    if not cfg.telegram.enabled or sec.telegram_bot_token is None or chat is None:
        log.info("Telegram not set up: no restart alert")
        return 0
    now = dt.datetime.now(dt.UTC)
    trading = is_trading_day(now.astimezone(IST).date(), REPO_ROOT / "config" / "calendar")[0]
    locked = not VAULT_ENV.exists()
    if not should_send(a.reminder, locked, trading):
        return 0
    text = message(now, a.reminder, trading, locked)
    asyncio.run(_send(sec.telegram_bot_token.get_secret_value(), chat, text))
    return 0


if __name__ == "__main__":
    sys.exit(main())
