import os
import sys
from pathlib import Path

from cryptography.fernet import Fernet

sys.path.insert(0, str(Path(__file__).parent.parent))
os.environ["TELEGRAM_BOT_TOKEN"] = "1:test"
os.environ["ENCRYPTION_KEY"] = Fernet.generate_key().decode()
os.environ["HARDCOVER_OAUTH_CLIENT_ID"] = "test-client"
