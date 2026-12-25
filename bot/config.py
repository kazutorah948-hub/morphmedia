"""Application configuration loaded from environment variables."""

import os

from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN: str = os.getenv("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    raise RuntimeError(
        "BOT_TOKEN environment variable is not set. "
        "Please define BOT_TOKEN in your .env file or Railway environment variables."
    )

MAX_DOWNLOAD_SIZE_MB: int = 20
MAX_UPLOAD_SIZE_MB: int = 50
MAX_DOWNLOAD_SIZE_BYTES: int = MAX_DOWNLOAD_SIZE_MB * 1024 * 1024
MAX_UPLOAD_SIZE_BYTES: int = MAX_UPLOAD_SIZE_MB * 1024 * 1024

TEMP_DIR: str = "temp"
