"""Secrets and identity from .env. Everything tunable lives in the database (db.settings)."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")


def _require(name: str) -> str:
    val = os.getenv(name, "").strip()
    if not val:
        raise SystemExit(f"Missing required env var: {name} (see .env.example)")
    return val


def _int_env(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        raise SystemExit(f"{name} must be an integer, got {raw!r}")


BOT_TOKEN = _require("BOT_TOKEN")

try:
    ADMIN_IDS = frozenset(
        int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x
    )
except ValueError:
    raise SystemExit("ADMIN_IDS must be comma-separated numeric Telegram user IDs.")
if not ADMIN_IDS:
    raise SystemExit("ADMIN_IDS is empty. Set at least one Telegram user ID.")

# First-run seeds for the settings table. After that the values are edited from
# the bot (⚙️ تنظیمات) and these env vars are ignored.
SEED_SETTINGS = {
    "command_timeout": _int_env("COMMAND_TIMEOUT", 300),
    "connect_timeout": _int_env("CONNECT_TIMEOUT", 15),
    "max_upload_mb": _int_env("MAX_DOWNLOAD_MB", 20),   # user -> bot -> server
    "max_send_mb": _int_env("MAX_SEND_MB", 50),         # server -> bot -> user
    "stream_minutes": _int_env("STREAM_MINUTES", 10),
}

# Set when running against a local Bot API server (raises Telegram's file limits).
BOT_API_URL = os.getenv("BOT_API_URL", "").strip() or None

DB_PATH = BASE_DIR / "sshbot.db"
KEY_PATH = BASE_DIR / "secret.key"
AUDIT_LOG = BASE_DIR / "audit.log"


if __name__ == "__main__":
    print(f"admins={sorted(ADMIN_IDS)} seeds={SEED_SETTINGS} api={BOT_API_URL}")
    print("config.py OK")
