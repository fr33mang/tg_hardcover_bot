import os

from cryptography.fernet import Fernet

from hardcover.oauth import OAuthClient

TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
DATABASE_PATH = os.environ.get("DATABASE_PATH", "/data/bot.db")
HARDCOVER_API_URL = "https://api.hardcover.app/v1/graphql"

# Scopes the bot needs (read:me:content is the public profile: plain read:me would add the email). The link opens Hardcover's "New API key" form with them pre-checked.
HARDCOVER_SCOPES = ["read:me:content", "read:catalog", "read:library", "write:library", "read:lists", "write:lists"]
HARDCOVER_NEW_KEY_URL = "https://hardcover.app/account/api/keys/new?scope=" + "+".join(HARDCOVER_SCOPES)

# Client id of the bot's app (hardcover.app/account/developer-apps), type "Mobile, desktop, or CLI" with the
# Device Authorization Grant on. Without it the bot falls back to asking for an API key.
_oauth_client_id = os.environ.get("HARDCOVER_OAUTH_CLIENT_ID", "").strip()
OAUTH = OAuthClient(_oauth_client_id, HARDCOVER_SCOPES, user_agent="tg-hardcover-bot") if _oauth_client_id else None

_key = os.environ.get("ENCRYPTION_KEY")
if not _key:
    raise RuntimeError(
        'ENCRYPTION_KEY is not set. Generate one with: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"'
    )

FERNET = Fernet(_key.encode())
