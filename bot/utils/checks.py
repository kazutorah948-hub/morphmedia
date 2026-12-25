"""Startup environment checks and temporary directory management."""

import shutil
from pathlib import Path

from bot.config import TEMP_DIR

REQUIRED_BINARIES: tuple[str, ...] = ("ffmpeg", "ffprobe")


def check_ffmpeg() -> None:
    """Verify that ffmpeg and ffprobe are available on PATH.

    Raises:
        RuntimeError: If one or more required binaries are missing.
    """
    missing = [binary for binary in REQUIRED_BINARIES if shutil.which(binary) is None]
    if missing:
        missing_list = ", ".join(missing)
        raise RuntimeError(
            f"Required media tool(s) not found on PATH: {missing_list}. "
            "Install ffmpeg (which provides both ffmpeg and ffprobe) before starting the bot."
        )


def reset_temp_dir(temp_dir: str = TEMP_DIR) -> Path:
    """Remove stale temporary directory contents and recreate an empty directory.

    Args:
        temp_dir: Path to the temporary working directory.

    Returns:
        Path object pointing to the freshly created directory.
    """
    path = Path(temp_dir)
    if path.exists():
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()

    path.mkdir(parents=True, exist_ok=True)
    return path
