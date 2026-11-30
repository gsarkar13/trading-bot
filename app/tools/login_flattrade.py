"""Daily Flattrade login for LIVE execution: `python -m app.tools.login_flattrade`.

Run it ON THE EXECUTION SERVER: Flattrade issues the token only to the API key's
registered static IP. Open the printed link (phone is fine), log in, then paste the
address you land on (it contains request_code=...) here or to the Telegram bot.
The token is stored encrypted in the vault and never shown again.
"""

from __future__ import annotations

import datetime as dt
import sys

from app.adapters.flattrade import auth
from app.config.secrets import Secrets
from app.core.timeutil import IST


def finish(pasted: str, sec: Secrets, vault: object) -> dt.datetime:
    """Shared with the Telegram bot. Returns the token's expiry."""
    assert sec.flattrade_api_key and sec.flattrade_api_secret
    code = auth.parse_redirect(pasted)
    token, client = auth.exchange(
        sec.flattrade_api_key.get_secret_value(), code, sec.flattrade_api_secret.get_secret_value()
    )
    now = dt.datetime.now(dt.UTC)
    t = auth.FlattradeToken(
        token,
        client or (sec.flattrade_user_id.get_secret_value() if sec.flattrade_user_id else ""),
        now,
        auth.token_expiry(now),
    )
    vault.put(auth.VAULT_KEY, t.to_json())  # type: ignore[attr-defined]
    return t.expires_at


def main() -> int:  # pragma: no cover - interactive
    from app.adapters.fyers.session import open_vault

    sec = Secrets()
    if not (sec.flattrade_api_key and sec.flattrade_api_secret):
        print("Set ALGO_FLATTRADE_API_KEY and ALGO_FLATTRADE_API_SECRET in .env first.")
        return 2
    vault = open_vault(sec)
    print("\n1) Open this link, log in to Flattrade:\n")
    print("   " + auth.login_url(sec.flattrade_api_key.get_secret_value()))
    print("\n2) Paste the full address you land on (contains request_code=), then Enter:")
    try:
        exp = finish(input("> "), sec, vault)
    except auth.FlattradeLoginError as e:
        print(f"Login failed: {e}")
        return 1
    print(f"\nLogged in. Valid until {exp.astimezone(IST):%Y-%m-%d %H:%M} IST.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
