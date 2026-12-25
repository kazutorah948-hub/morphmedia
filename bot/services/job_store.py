"""In-memory job store mapping short job IDs to Telegram media metadata."""

from dataclasses import dataclass
import time
from typing import Literal
from uuid import uuid4

MediaType = Literal["video", "audio"]

DEFAULT_TTL_SECONDS: int = 1800  # 30 minutes
VALID_MEDIA_TYPES: frozenset[str] = frozenset({"video", "audio"})


@dataclass(slots=True)
class MediaJob:
    """Represents a pending media processing job created from a user upload."""

    job_id: str
    user_id: int
    file_id: str
    file_name: str
    media_type: MediaType
    file_size: int
    created_at: float
    type_label: str = ""


_jobs: dict[str, MediaJob] = {}


def create_job(
    user_id: int,
    file_id: str,
    file_name: str,
    media_type: MediaType,
    file_size: int,
    type_label: str = "",
) -> str:
    """Store a new media job and return its short 8-character hex identifier.

    Args:
        user_id: Telegram user ID of the job owner.
        file_id: Telegram file_id used later to download the media.
        file_name: Original or fallback filename.
        media_type: Normalized media category ("video" or "audio").
        file_size: File size in bytes.
        type_label: Optional localized label describing the uploaded media type.

    Returns:
        Short 8-character unique job_id suitable for Telegram callback_data.

    Raises:
        ValueError: If media_type is not "video" or "audio".
    """
    if media_type not in VALID_MEDIA_TYPES:
        raise ValueError(f"Unsupported media_type: {media_type!r}. Expected 'video' or 'audio'.")

    cleanup_expired()

    job_id = uuid4().hex[:8]
    while job_id in _jobs:
        job_id = uuid4().hex[:8]

    default_label = "Видео" if media_type == "video" else "Аудио"

    _jobs[job_id] = MediaJob(
        job_id=job_id,
        user_id=user_id,
        file_id=file_id,
        file_name=file_name,
        media_type=media_type,
        file_size=file_size,
        created_at=time.time(),
        type_label=type_label or default_label,
    )
    return job_id


def get_job(job_id: str, ttl_seconds: int = DEFAULT_TTL_SECONDS) -> MediaJob | None:
    """Retrieve a stored job by ID, returning None if missing or expired.

    Args:
        job_id: Short job identifier.
        ttl_seconds: Maximum job age in seconds before expiration.

    Returns:
        Matching MediaJob instance or None if not found / expired.
    """
    job = _jobs.get(job_id)
    if job is None:
        return None

    if time.time() - job.created_at > ttl_seconds:
        _jobs.pop(job_id, None)
        return None

    return job


def cleanup_expired(ttl_seconds: int = DEFAULT_TTL_SECONDS) -> int:
    """Delete all jobs older than ttl_seconds from memory.

    Args:
        ttl_seconds: Expiration threshold in seconds (defaults to 1800 / 30 minutes).

    Returns:
        Number of expired jobs removed.
    """
    now = time.time()
    expired_ids = [
        job_id
        for job_id, job in _jobs.items()
        if now - job.created_at > ttl_seconds
    ]
    for job_id in expired_ids:
        _jobs.pop(job_id, None)

    return len(expired_ids)


def delete_job(job_id: str) -> None:
    """Remove a job from the store if it exists."""
    _jobs.pop(job_id, None)
