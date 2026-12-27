"""The user's Hardcover session: an OAuth token pair, refreshed on the fly."""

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
    current = await db.get_oauth_token(telegram_id)
    if not current or not _needs_refresh(current):
        return current.access_token if current else None
    async with _locks[telegram_id]:
        current = await db.get_oauth_token(telegram_id)  # another update may have refreshed it meanwhile
        if not current or not _needs_refresh(current):
            return current.access_token if current else None
        try:
            token = await OAUTH.refresh(current.refresh_token)
        except OAuthError as e:
            if e.code != "invalid_grant":  # our misconfiguration, not a dead session: keep the tokens
                logging.error("Token refresh failed for user %s: %s", telegram_id, e)
                return current.access_token
            logging.info("Hardcover session of user %s is over: %s", telegram_id, e)
            await db.clear_oauth_token(telegram_id)
            return None
        except OAuthUnavailable as e:
            logging.warning("Token refresh postponed for user %s: %s", telegram_id, e)
            return current.access_token
        await db.update_oauth_token(telegram_id, token)
        return token.access_token


async def sign_in(telegram_id: int, token: OAuthToken, username: str | None, language: str) -> None:
    async with _locks[telegram_id]:
        await db.save_token(telegram_id, token, username, language)


async def sign_out(telegram_id: int) -> None:
    """Forget the user and end the session on Hardcover's side too."""
    async with _locks[telegram_id]:
        current = await db.get_oauth_token(telegram_id)
        await db.delete_token(telegram_id)
    if current:
        try:
            await OAUTH.revoke(current.refresh_token)
        except (OAuthError, OAuthUnavailable) as e:
            logging.warning("Could not revoke the session of user %s: %s", telegram_id, e)


def _needs_refresh(token: OAuthToken) -> bool:
    return token.expires_at - REFRESH_LEEWAY <= time.time()
