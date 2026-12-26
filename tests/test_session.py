import asyncio
import sqlite3
import time

import pytest

import db
import session
from hardcover.oauth import OAuthError, OAuthToken, OAuthUnavailable

USER = 42
WEEK = 7 * 24 * 3600


class FakeOAuth:
    def __init__(self, error=None):
        self.error, self.refreshed, self.revoked = error, [], []

    async def refresh(self, refresh_token):
        self.refreshed.append(refresh_token)
        await asyncio.sleep(0.01)
        if self.error:
            raise self.error
        return OAuthToken("at_new", "rt_new", int(time.time()) + WEEK)

    async def revoke(self, refresh_token):
        self.revoked.append(refresh_token)
        if self.error:
            raise self.error


@pytest.fixture
def run(tmp_path, monkeypatch):
    """Run a scenario against a fresh DB holding an OAuth session that expires in `left` seconds."""
    path = str(tmp_path / "bot.db")
    monkeypatch.setattr(db, "DATABASE_PATH", path)
    session._locks.clear()
    db._lang_cache.clear()

    def _run(fake, scenario, left=60):
        monkeypatch.setattr(session, "OAUTH", fake)

        async def main():
            await db.init_db()
            await session.sign_in(USER, "at", "me", "en", OAuthToken("at", "rt", int(time.time()) + left))
            return await scenario()

        return asyncio.run(main())

    _run.path = path
    return _run


def test_fresh_token_is_used_as_is(run):
    fake = FakeOAuth()
    assert run(fake, lambda: session.get_token(USER), left=WEEK) == "at"
    assert fake.refreshed == []


def test_concurrent_updates_spend_the_refresh_token_once(run):
    fake = FakeOAuth()

    async def scenario():
        tokens = await asyncio.gather(*[session.get_token(USER) for _ in range(5)])
        return tokens, await db.get_credentials(USER)

    tokens, creds = run(fake, scenario)
    assert tokens == ["at_new"] * 5
    assert fake.refreshed == ["rt"]
    assert creds.refresh_token == "rt_new"


def test_dead_session_signs_out_but_keeps_language(run):
    async def scenario():
        return await session.get_token(USER), await session.get_token(USER), await db.get_language(USER)

    assert run(FakeOAuth(OAuthError("invalid_grant")), scenario) == (None, None, "en")


@pytest.mark.parametrize("error", [OAuthUnavailable("503"), OAuthError("invalid_client")])
def test_other_failures_keep_the_session(run, error):
    async def scenario():
        return await session.get_token(USER), await db.get_credentials(USER)

    token, creds = run(FakeOAuth(error), scenario)
    assert token == "at" and creds.refresh_token == "rt"


def test_api_key_never_refreshes_and_replaces_oauth(run):
    fake = FakeOAuth()

    async def scenario():
        await session.sign_in(USER, "key", "me", "en")
        return await session.get_token(USER), await db.get_credentials(USER)

    token, creds = run(fake, scenario)
    assert token == "key" and creds.refresh_token is None and creds.expires_at is None
    assert fake.refreshed == []


@pytest.mark.parametrize("error", [None, OAuthUnavailable("down")])
def test_sign_out_revokes_and_forgets(run, error):
    fake = FakeOAuth(error)

    async def scenario():
        await session.sign_out(USER)
        return await db.get_credentials(USER)

    assert run(fake, scenario) is None
    assert fake.revoked == ["rt"]


def test_tokens_are_encrypted_and_old_db_migrates(run):
    old = sqlite3.connect(run.path)
    old.execute(
        "CREATE TABLE users (telegram_id INTEGER PRIMARY KEY, bearer_token TEXT NOT NULL DEFAULT '',"
        " hardcover_username TEXT, created_at TEXT)"
    )
    old.execute("INSERT INTO users (telegram_id, bearer_token) VALUES (7, ?)", (db._encrypt("legacy"),))
    old.commit()

    assert run(FakeOAuth(), lambda: session.get_token(7)) == "legacy"
    row = old.execute("SELECT bearer_token, refresh_token FROM users WHERE telegram_id = ?", (USER,)).fetchone()
    assert "at" != row[0] and "rt" != row[1] and all(v.startswith("gAAAA") for v in row)
