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
    session._retry_at.clear()
    db._lang_cache.clear()

    def _run(fake, scenario, left=60):
        monkeypatch.setattr(session, "OAUTH", fake)

        async def main():
            await db.init_db()
            await session.sign_in(USER, OAuthToken("at", "rt", int(time.time()) + left), "me", "en")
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
        return tokens, await db.get_oauth_token(USER)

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
        return await session.get_token(USER), await db.get_oauth_token(USER)

    token, creds = run(FakeOAuth(error), scenario)
    assert token == "at" and creds.refresh_token == "rt"


def test_failed_refresh_is_not_repeated_while_the_token_works(run):
    fake = FakeOAuth(OAuthUnavailable("503"))

    async def scenario():
        return await asyncio.gather(*[session.get_token(USER) for _ in range(5)])

    assert run(fake, scenario) == ["at"] * 5
    assert fake.refreshed == ["rt"]


def test_expired_token_is_refreshed_despite_a_recent_failure(run):
    fake = FakeOAuth()

    async def scenario():
        session._retry_at[USER] = time.time() + 300
        return await session.get_token(USER)

    assert run(fake, scenario, left=-1) == "at_new"


def test_rejected_token_is_renewed(run):
    async def scenario():
        gen = session._generation[USER]
        renewed = await session.renew_token(USER, gen, "at")
        return renewed, await session.renew_token(USER, gen, "at")  # a second request that failed with the old one

    fake = FakeOAuth()
    assert run(fake, scenario, left=WEEK) == ("at_new", "at_new")
    assert fake.refreshed == ["rt"]


def test_real_migration_errors_are_not_hidden(run, monkeypatch):
    monkeypatch.setattr(db, "DEFAULT_LANG", "it's broken")
    with pytest.raises(sqlite3.OperationalError):
        run(FakeOAuth(), lambda: session.get_token(USER))


@pytest.mark.parametrize("error", [None, OAuthUnavailable("down")])
def test_sign_out_revokes_and_forgets(run, error):
    fake = FakeOAuth(error)

    async def scenario():
        return await session.sign_out(USER), await db.get_oauth_token(USER)

    assert run(fake, scenario) == (error is None, None)
    assert fake.revoked == ["rt"]


def test_old_db_migrates_and_its_api_key_is_erased(run):
    old = sqlite3.connect(run.path)
    old.execute(
        "CREATE TABLE users (telegram_id INTEGER PRIMARY KEY, bearer_token TEXT NOT NULL DEFAULT '',"
        " hardcover_username TEXT, created_at TEXT, language TEXT NOT NULL DEFAULT 'ru')"
    )
    old.execute("INSERT INTO users (telegram_id, bearer_token, language) VALUES (7, 'old key', 'en')")
    old.commit()

    async def scenario():
        await db.init_db()  # a restart must not touch live sessions
        return await session.get_token(7), await db.get_language(7), await session.get_token(USER)

    assert run(FakeOAuth(), scenario, left=WEEK) == (None, "en", "at")
    assert old.execute("SELECT access_token FROM users WHERE telegram_id = 7").fetchone() == ("",)
    stored = old.execute("SELECT access_token, refresh_token FROM users WHERE telegram_id = ?", (USER,)).fetchone()
    assert all(v.startswith("gAAAA") for v in stored)  # encrypted at rest
