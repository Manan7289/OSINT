"""Shared test configuration.

Runs before any backend module is imported, so the suite never touches the
developer's real database, vault key or .env file, and never contacts live feeds.
"""

from __future__ import annotations

import atexit
import os
import shutil
import tempfile

_TMP_DATA_DIR = tempfile.mkdtemp(prefix="localosint-tests-")
atexit.register(shutil.rmtree, _TMP_DATA_DIR, ignore_errors=True)

os.environ["LOCALOSINT_SKIP_DOTENV"] = "1"
os.environ["LOCALOSINT_DATA_DIR"] = _TMP_DATA_DIR
os.environ["LOCALOSINT_DB_PATH"] = os.path.join(_TMP_DATA_DIR, "localosint.db")
os.environ["OFFLINE_MODE"] = "true"
os.environ["LOCALOSINT_ALLOWED_HOSTS"] = "testserver"
for _name in ("LOCALOSINT_SECRET_KEY", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "DISCORD_WEBHOOK_URL"):
    os.environ.pop(_name, None)
