"""Place one test call through CallMeBot (D172), to check the setup.

    sudo algo-tool call_test

Needs ALGO_CALLMEBOT_USER in .env (your Telegram username, e.g. @name) and a one-time
/start to @CallMeBot_txtbot in Telegram. Ignores the call window; places nothing else.
"""

from __future__ import annotations

import sys


def main() -> int:  # pragma: no cover - network
    from app.config.loader import load_config
    from app.config.secrets import Secrets
    from app.telegram.caller import CallMeBot

    sec = Secrets()
    if sec.callmebot_user is None:
        print("Set ALGO_CALLMEBOT_USER=@your_telegram_username in .env first (RUNBOOK 13).")
        return 2
    c = load_config().telegram.call
    bot = CallMeBot(sec.callmebot_user.get_secret_value(), c.lang, c.repeat)
    try:
        answer = bot(
            "This is a test call from your trading server. Urgent alerts will ring like this."
        )
    except Exception as e:
        print(f"The call could not be placed: {type(e).__name__}: {str(e)[:200]}")
        return 1
    print("CallMeBot answered:", " ".join(answer.split())[:300])
    print("Your Telegram should ring now. If not: send /start to @CallMeBot_txtbot, and allow")
    print("calls in Telegram's Privacy settings (Calls: Everybody, or add CallMeBot).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
