import json
import sqlite3

import aiosqlite

from config import DATABASE_PATH, FERNET
from hardcover.oauth import OAuthToken
from i18n import DEFAULT_LANG

_lang_cache: dict[int, str] = {}


async def init_db():
    async with aiosqlite.connect(DATABASE_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                telegram_id INTEGER PRIMARY KEY,
                access_token TEXT NOT NULL DEFAULT '',
                hardcover_username TEXT,
                created_at TEXT DEFAULT (datetime('now'))
            )
        """)
        await db.commit()
        for ddl in (
            f"ALTER TABLE users ADD COLUMN language TEXT NOT NULL DEFAULT '{DEFAULT_LANG}'",
            "ALTER TABLE users ADD COLUMN screen_message_id INTEGER",
            "ALTER TABLE users ADD COLUMN nav_context TEXT",
            "ALTER TABLE users RENAME COLUMN bearer_token TO access_token",
            "ALTER TABLE users ADD COLUMN refresh_token TEXT",
            "ALTER TABLE users ADD COLUMN token_expires_at INTEGER",
        ):
            try:
                await db.execute(ddl)
                await db.commit()
            except sqlite3.OperationalError as e:
                if "duplicate column" not in str(e) and "no such column" not in str(e):
                    raise  # anything but "already applied" is a real failure
        # API keys from before OAuth are not used any more: do not keep them around
        await db.execute("UPDATE users SET access_token = '' WHERE refresh_token IS NULL AND access_token != ''")
        await db.commit()


def _encrypt(value: str) -> str:
    return FERNET.encrypt(value.encode()).decode()


def _decrypt(value: str) -> str:
    return FERNET.decrypt(value.encode()).decode()


async def save_token(
    telegram_id: int, token: OAuthToken, username: str | None = None, language: str = DEFAULT_LANG
) -> None:
    """Store the session; ``language`` only applies to a brand-new user (an existing choice is kept)."""
    async with aiosqlite.connect(DATABASE_PATH) as db:
        await db.execute(
            """INSERT INTO users (telegram_id, access_token, refresh_token, token_expires_at,
                                  hardcover_username, language)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(telegram_id) DO UPDATE SET
                 access_token=excluded.access_token,
                 refresh_token=excluded.refresh_token,
                 token_expires_at=excluded.token_expires_at,
                 hardcover_username=excluded.hardcover_username""",
            (
                telegram_id,
                _encrypt(token.access_token),
                _encrypt(token.refresh_token),
                token.expires_at,
                username,
                language,
            ),
        )
        await db.commit()
    _lang_cache.pop(telegram_id, None)


async def get_oauth_token(telegram_id: int) -> OAuthToken | None:
    """The stored session as it is; use session.get_token to get a token that is still valid."""
    async with aiosqlite.connect(DATABASE_PATH) as db:
        async with db.execute(
            "SELECT access_token, refresh_token, token_expires_at FROM users WHERE telegram_id = ?", (telegram_id,)
        ) as cursor:
            row = await cursor.fetchone()
    if not row or not row[0]:
        return None
    return OAuthToken(_decrypt(row[0]), _decrypt(row[1]), row[2])


async def update_oauth_token(telegram_id: int, token: OAuthToken) -> None:
    async with aiosqlite.connect(DATABASE_PATH) as db:
        await db.execute(
            "UPDATE users SET access_token = ?, refresh_token = ?, token_expires_at = ? WHERE telegram_id = ?",
            (_encrypt(token.access_token), _encrypt(token.refresh_token), token.expires_at, telegram_id),
        )
        await db.commit()


async def clear_oauth_token(telegram_id: int) -> None:
    """Sign the user out but keep their settings (the language)."""
    async with aiosqlite.connect(DATABASE_PATH) as db:
        await db.execute(
            "UPDATE users SET access_token = '', refresh_token = NULL, token_expires_at = NULL WHERE telegram_id = ?",
            (telegram_id,),
        )
        await db.commit()


async def delete_token(telegram_id: int):
    async with aiosqlite.connect(DATABASE_PATH) as db:
        await db.execute("DELETE FROM users WHERE telegram_id = ?", (telegram_id,))
        await db.commit()
    _lang_cache.pop(telegram_id, None)


async def get_language(telegram_id: int) -> str | None:
    """The user's chosen bot language, or None for someone not in the DB yet."""
    if telegram_id in _lang_cache:
        return _lang_cache[telegram_id]
    async with aiosqlite.connect(DATABASE_PATH) as db:
        async with db.execute("SELECT language FROM users WHERE telegram_id = ?", (telegram_id,)) as cursor:
            row = await cursor.fetchone()
    if not row:
        return None
    _lang_cache[telegram_id] = row[0]
    return row[0]


async def set_language(telegram_id: int, lang: str) -> None:
    async with aiosqlite.connect(DATABASE_PATH) as db:
        await db.execute(
            "UPDATE users SET language = ? WHERE telegram_id = ?",
            (lang, telegram_id),
        )
        await db.commit()
    _lang_cache[telegram_id] = lang


# --- screen state: the one "screen" message per chat and where "back" leads ---


async def get_screen_message(telegram_id: int) -> int | None:
    async with aiosqlite.connect(DATABASE_PATH) as db:
        async with db.execute("SELECT screen_message_id FROM users WHERE telegram_id = ?", (telegram_id,)) as cursor:
            row = await cursor.fetchone()
            return row[0] if row else None


async def set_screen_message(telegram_id: int, message_id: int | None) -> None:
    async with aiosqlite.connect(DATABASE_PATH) as db:
        await db.execute("UPDATE users SET screen_message_id = ? WHERE telegram_id = ?", (message_id, telegram_id))
        await db.commit()


async def get_nav_context(telegram_id: int) -> dict | None:
    async with aiosqlite.connect(DATABASE_PATH) as db:
        async with db.execute("SELECT nav_context FROM users WHERE telegram_id = ?", (telegram_id,)) as cursor:
            row = await cursor.fetchone()
            if not row or not row[0]:
                return None
            try:
                return json.loads(row[0])
            except ValueError:
                return None


async def set_nav_context(telegram_id: int, ctx: dict | None) -> None:
    payload = json.dumps(ctx, ensure_ascii=False) if ctx else None
    async with aiosqlite.connect(DATABASE_PATH) as db:
        await db.execute("UPDATE users SET nav_context = ? WHERE telegram_id = ?", (payload, telegram_id))
        await db.commit()
