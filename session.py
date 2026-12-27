"""The user's Hardcover session: an OAuth token pair, refreshed on the fly."""

import asyncio
import logging
import time
from collections import defaultdict
from functools import partial

import db
from api import HardcoverAPI
from config import OAUTH
from hardcover.oauth import OAuthError, OAuthToken, OAuthUnavailable

# Access tokens live for a week. Refreshing a day early means a Hardcover hiccup at that moment
# costs nothing (the old token still works) and a long import never outlives its token.
REFRESH_LEEWAY = 24 * 3600
# After a failed refresh, use the token we still have for a while instead of making every update wait.
REFRESH_RETRY = 5 * 60

# A refresh token works once and a replay revokes the session, so one refresh per user at a time.
_locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
_retry_at: dict[int, float] = {}
# Grows with every sign-in and sign-out. A client belongs to the sign-in it was made for: a long import
# must not continue in another Hardcover account just because the user has switched to it.
_generation: defaultdict[int, int] = defaultdict(int)
_background: set[asyncio.Task] = set()  # asyncio keeps only weak references to tasks


async def get_api(telegram_id: int) -> HardcoverAPI | None:
    """An API client acting as the user, or None if they have to sign in."""
    async with _locks[telegram_id]:
        token = await _current_token(telegram_id)
        generation = _generation[telegram_id]
    if not token:
        return None
    return HardcoverAPI(
        token,
        renew_token=partial(renew_token, telegram_id, generation),
        is_current=lambda: generation == _generation[telegram_id],
    )


async def get_token(telegram_id: int) -> str | None:
    """A Bearer token for the API, or None if the user has to sign in."""
    async with _locks[telegram_id]:
        return await _current_token(telegram_id)


async def _current_token(telegram_id: int) -> str | None:
    """The stored token, refreshed if it is about to expire (call it under the user's lock)."""
    current = await db.get_oauth_token(telegram_id)
    if not current or not _needs_refresh(telegram_id, current):
        return current.access_token if current else None
    try:
        token = await _refresh(telegram_id, current)
    except (OAuthError, OAuthUnavailable):
        return current.access_token
    return token.access_token if token else None


async def renew_token(telegram_id: int, generation: int, rejected: str) -> str | None:
    """A token to use instead of one Hardcover rejected; None if that session is over.

    Raises OAuthError or OAuthUnavailable if it could not be refreshed now: the session may well be alive.
    """
    async with _locks[telegram_id]:
        if generation != _generation[telegram_id]:
            return None
        current = await db.get_oauth_token(telegram_id)
        if not current or current.access_token != rejected:
            return current.access_token if current else None
        if time.time() < _retry_at.get(telegram_id, 0):
            raise OAuthUnavailable("a refresh has just failed")
        token = await _refresh(telegram_id, current)
        return token.access_token if token else None


async def _refresh(telegram_id: int, current: OAuthToken) -> OAuthToken | None:
    """Refresh and store the pair (call it under the user's lock). None if the session is over.

    Other failures say nothing about the session: they are raised and the stored tokens are kept.
    """
    try:
        token = await OAUTH.refresh(current.refresh_token)
    except (OAuthError, OAuthUnavailable) as e:
        if isinstance(e, OAuthError) and e.code == "invalid_grant":
            logging.info("Hardcover session of user %s is over: %s", telegram_id, e)
            await db.clear_oauth_token(telegram_id)
            return None
        logging.warning("Token refresh failed for user %s: %s", telegram_id, e)
        _retry_at[telegram_id] = time.time() + REFRESH_RETRY
        raise
    await db.update_oauth_token(telegram_id, token)
    _retry_at.pop(telegram_id, None)
    return token


async def sign_in(telegram_id: int, token: OAuthToken, username: str | None, language: str) -> None:
    """Store a new session and end the one it replaces, even if the caller is cancelled halfway."""
    task = asyncio.create_task(_sign_in(telegram_id, token, username, language))
    _background.add(task)
    task.add_done_callback(_background.discard)
    await asyncio.shield(task)


async def _sign_in(telegram_id: int, token: OAuthToken, username: str | None, language: str) -> None:
    async with _locks[telegram_id]:
        previous = await db.get_oauth_token(telegram_id)
        await db.save_token(telegram_id, token, username, language)
        _generation[telegram_id] += 1
        _retry_at.pop(telegram_id, None)
    if previous and previous.refresh_token != token.refresh_token:
        await revoke(telegram_id, previous)


async def sign_out(telegram_id: int) -> bool:
    """Forget the user and end the session on Hardcover's side; False if Hardcover did not confirm that."""
    async with _locks[telegram_id]:
        current = await db.get_oauth_token(telegram_id)
        await db.delete_token(telegram_id)
        _generation[telegram_id] += 1
        _retry_at.pop(telegram_id, None)
    return await revoke(telegram_id, current) if current else True


async def revoke(telegram_id: int, token: OAuthToken) -> bool:
    try:
        await OAUTH.revoke(token.refresh_token)
    except (OAuthError, OAuthUnavailable) as e:
        logging.warning("Could not revoke a session of user %s: %s", telegram_id, e)
        return False
    return True


def _needs_refresh(telegram_id: int, token: OAuthToken) -> bool:
    now = time.time()
    if token.expires_at - REFRESH_LEEWAY > now:
        return False
    still_valid = token.expires_at > now
    return not (still_valid and now < _retry_at.get(telegram_id, 0))
