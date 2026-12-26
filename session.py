"""The user's Hardcover session: a pasted API key, or an OAuth pair refreshed on the fly."""

import asyncio
import logging
import time
from collections import defaultdict

import db
from config import OAUTH
from hardcover.oauth import OAuthError, OAuthToken, OAuthUnavailable

# Access tokens live for a week. Refreshing a day early means a Hardcover hiccup at that moment
# costs nothing (the old token still works) and a long import never outlives its token.
REFRESH_LEEWAY = 24 * 3600

# A refresh token works once and a replay revokes the session, so one refresh per user at a time.
_locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)


async def get_token(telegram_id: int) -> str | None:
    """A Bearer token for the API, or None if the user has to sign in."""
    creds = await db.get_credentials(telegram_id)
    if not _needs_refresh(creds):
        return creds.access_token if creds else None
    async with _locks[telegram_id]:
        creds = await db.get_credentials(telegram_id)  # another update may have refreshed it meanwhile
        if not _needs_refresh(creds):
            return creds.access_token if creds else None
        try:
            token = await OAUTH.refresh(creds.refresh_token)
        except OAuthError as e:
            if e.code != "invalid_grant":  # our misconfiguration, not a dead session: keep the tokens
                logging.error("Token refresh failed for user %s: %s", telegram_id, e)
                return creds.access_token
            logging.info("Hardcover session of user %s is over: %s", telegram_id, e)
            await db.clear_credentials(telegram_id)
            return None
        except OAuthUnavailable as e:
            logging.warning("Token refresh postponed for user %s: %s", telegram_id, e)
            return creds.access_token
        await db.update_oauth_token(telegram_id, token)
        return token.access_token


async def sign_in(
    telegram_id: int, access_token: str, username: str | None, language: str, oauth: OAuthToken | None = None
) -> None:
    async with _locks[telegram_id]:
        await db.save_token(
            telegram_id,
            access_token,
            username,
            language=language,
            refresh_token=oauth.refresh_token if oauth else None,
            expires_at=oauth.expires_at if oauth else None,
        )


async def sign_out(telegram_id: int) -> None:
    """Forget the user and, for an OAuth session, end it on Hardcover's side too."""
    async with _locks[telegram_id]:
        creds = await db.get_credentials(telegram_id)
        await db.delete_token(telegram_id)
    if creds and creds.refresh_token and OAUTH:
        try:
            await OAUTH.revoke(creds.refresh_token)
        except (OAuthError, OAuthUnavailable) as e:
            logging.warning("Could not revoke the session of user %s: %s", telegram_id, e)


def _needs_refresh(creds: "db.Credentials | None") -> bool:
    return bool(
        OAUTH and creds and creds.refresh_token and (creds.expires_at or 0) - REFRESH_LEEWAY <= int(time.time())
    )
