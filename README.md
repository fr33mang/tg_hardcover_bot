# Hardcover Telegram Bot

Telegram bot for [Hardcover.app](https://hardcover.app) — search books, manage your library and lists, rate books and track reading progress.

> **Disclaimer:** This is an unofficial bot and is not affiliated with or endorsed by Hardcover. It uses the [Hardcover public API](https://hardcover.app/account/api).

The bot is available at [@hardcoverapp_bot](https://t.me/hardcoverapp_bot).

## Features

- **Search** — find books by title or ISBN, browse paginated results
- **Book card** — cover, description, series; set the status, rate the book, add it to a list
- **Reading progress** — add pages in one tap, or type a page number or a percentage
- **Library** — view all 6 reading statuses with book counts
- **Lists** — browse your Hardcover lists, add and remove books
- **Goodreads import** — import your library from a Goodreads CSV export
- **Inline mode** — search books from any chat via `@botname query`
- **Sign-in with Hardcover** — OAuth: approve access on the site, no API key to copy; `/logout` revokes it
- **Encrypted storage** — OAuth tokens are encrypted at rest using Fernet (AES-128)
- **Two languages** — English and Russian

## Setup

1. Clone the repo and install dependencies:
   ```bash
   cp .env.example .env
   uv sync
   ```

2. Fill in `.env`:
   ```
   TELEGRAM_BOT_TOKEN=your_bot_token_here
   ```

3. Generate an encryption key and add it to `.env`:
   ```bash
   uv run python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
   ```
   ```
   ENCRYPTION_KEY=your_generated_key_here
   ```

4. Register an app at [hardcover.app/account/developer-apps/new](https://hardcover.app/account/developer-apps/new) so users can sign in with OAuth:
   - Application type: **Mobile, desktop, or CLI**, with **Device Authorization Grant** on
   - Scopes: `read:me:content read:catalog read:library write:library read:lists write:lists`

   Put its client id in `.env` as `HARDCOVER_OAUTH_CLIENT_ID`.

5. Run:
   ```bash
   ./dev.sh
   ```
   It loads `.env`, keeps the database in `./data/bot.db`, and restarts the bot when the code changes.

## Deployment

```bash
docker compose up -d --build
```

The database lives in `./data`, which is mounted into the container. Back it up together with `ENCRYPTION_KEY`: without the key the stored tokens cannot be read. Schema changes are applied at startup.

Run a single instance per bot token: Telegram splits updates between pollers, and refresh tokens are single-use.

## Commands

| Command | Description |
|---|---|
| `/start` | Sign in, or show the menu if you already are |
| `/search <query>` | Search for books |
| `/library` | View your library by reading status |
| `/import` | Import library from Goodreads CSV |
| `/language` | Change the bot language |
| `/help` | Show available commands |
| `/login` | Sign in with Hardcover; to switch accounts, `/logout` first |
| `/logout` | Sign out, revoke access and delete your data from the bot |
| `/cancel` | Cancel the current sign-in or input |

You can also just send any text message to search. The buttons below the chat open what you are reading, the library, search and settings. Signing in works only in a private chat with the bot.

## Adding a New Language

Translations live in the `locales/` directory. Each language is a single Python file with a `STRINGS` dict.

**Steps to add a new language:**

1. **Copy the English locale file** and rename it to the [IETF language tag](https://en.wikipedia.org/wiki/IETF_language_tag) prefix (e.g. `de` for German):
   ```bash
   cp locales/en.py locales/de.py
   ```

2. **Translate the values** in `locales/de.py`. Do not change the keys — they must match exactly across all locale files. Keep format placeholders like `{username}` as-is.

3. **Register the language** in `i18n.py`:
   ```python
   from locales import en, ru, de  # add de

   SUPPORTED_LANGS = {
       "ru": ru.STRINGS,
       "en": en.STRINGS,
       "de": de.STRINGS,  # add this line
   }
   ```

4. **Add the display name** in `handlers/language.py`:
   ```python
   LANG_NAMES = {
       "ru": "🇷🇺 Русский",
       "en": "🇬🇧 English",
       "de": "🇩🇪 Deutsch",  # add this line
   }
   ```

**Notes:**
- If a key is missing in a locale file, the bot automatically falls back to English.
- Telegram's `language_code` is used to auto-detect the language for new users. They can always override it with `/language`.

## Stack

- Python 3.12
- [aiogram 3](https://docs.aiogram.dev/)
- [Hardcover GraphQL API](https://docs.hardcover.app/api/getting-started/) and [OAuth](https://docs.hardcover.app/api/oauth)
- SQLite (via aiosqlite)

## Tests

```bash
uv run pytest
```

They fake Telegram and Hardcover, so they need neither tokens nor network. CI runs them together with the linters.
