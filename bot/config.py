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


def _parse_positive_int(env_name: str, default: int) -> int:
    """Parse a positive integer from an environment variable with a default."""
    raw = os.getenv(env_name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise RuntimeError(f"{env_name} must be a positive integer, got {raw!r}.") from exc
    if value < 1:
        raise RuntimeError(f"{env_name} must be >= 1, got {value}.")
    return value


MAX_CONCURRENT_JOBS: int = _parse_positive_int("MAX_CONCURRENT_JOBS", default=2)
YTDLP_COOKIES_B64: str = os.getenv("YTDLP_COOKIES_B64", "").strip()
