"""Formatting helpers for human-readable file sizes and clean output filenames."""

from pathlib import Path
import re

_INVALID_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_MULTISPACE = re.compile(r"\s+")


def format_file_size(size_bytes: int | None) -> str:
    """Format a byte count into a concise Ukrainian human-readable string.

    Examples:
        552960 -> "540 КБ"
        14889779 -> "14.2 МБ"
    """
    if size_bytes is None or size_bytes <= 0:
        return "невідомий"
    if size_bytes < 1024:
        return f"{size_bytes} Б"
    if size_bytes < 1024 * 1024:
        kilobytes = round(size_bytes / 1024)
        if kilobytes >= 1024:
            return f"{size_bytes / (1024 * 1024):.1f} МБ"
        return f"{kilobytes} КБ"
    if size_bytes < 1024 * 1024 * 1024:
        return f"{size_bytes / (1024 * 1024):.1f} МБ"
    return f"{size_bytes / (1024 * 1024 * 1024):.2f} ГБ"


def build_output_filename(
    original_name: str,
    new_extension: str,
    fallback_stem: str = "media",
) -> str:
    """Create a clean output filename based on an original filename and target extension.

    Args:
        original_name: Original uploaded filename (may include path or unsafe chars).
        new_extension: Target extension with or without leading dot (e.g. ".mp3").
        fallback_stem: Fallback base name if the original stem becomes empty.

    Returns:
        Sanitized filename ending with the requested extension.
    """
    ext = new_extension.lstrip(".")
    base_name = Path(original_name).name
    stem = Path(base_name).stem

    cleaned = _INVALID_FILENAME_CHARS.sub(" ", stem)
    cleaned = _MULTISPACE.sub(" ", cleaned).strip(" ._-")
    if not cleaned:
        cleaned = fallback_stem

    # Keep filenames reasonably short for Telegram clients.
    cleaned = cleaned[:80].rstrip(" ._-") or fallback_stem
    return f"{cleaned}.{ext}"
