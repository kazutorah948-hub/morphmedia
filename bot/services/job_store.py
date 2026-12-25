"""In-memory job store mapping short IDs to Telegram media metadata and URLs."""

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


@dataclass(slots=True)
class UrlJob:
    """Represents a validated URL waiting for format choice (video/audio)."""

    url_id: str
    user_id: int
    url: str
    created_at: float


_jobs: dict[str, MediaJob] = {}
_url_jobs: dict[str, UrlJob] = {}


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

    default_label = "Відео" if media_type == "video" else "Аудіо"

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
    """Retrieve a stored job by ID, returning None if missing or expired."""
    job = _jobs.get(job_id)
    if job is None:
        return None

    if time.time() - job.created_at > ttl_seconds:
        _jobs.pop(job_id, None)
        return None

    return job


def delete_job(job_id: str) -> None:
    """Remove a media job from the store if it exists."""
    _jobs.pop(job_id, None)


def create_url_job(user_id: int, url: str) -> str:
    """Store a validated download URL under a short 8-character hex ID."""
    cleanup_expired()

    url_id = uuid4().hex[:8]
    while url_id in _url_jobs:
        url_id = uuid4().hex[:8]

    _url_jobs[url_id] = UrlJob(
        url_id=url_id,
        user_id=user_id,
        url=url,
        created_at=time.time(),
    )
    return url_id


def get_url_job(url_id: str, ttl_seconds: int = DEFAULT_TTL_SECONDS) -> UrlJob | None:
    """Retrieve a stored URL job by ID, returning None if missing or expired."""
    job = _url_jobs.get(url_id)
    if job is None:
        return None

    if time.time() - job.created_at > ttl_seconds:
        _url_jobs.pop(url_id, None)
        return None

    return job


def delete_url_job(url_id: str) -> None:
    """Remove a URL job from the store if it exists."""
    _url_jobs.pop(url_id, None)


def cleanup_expired(ttl_seconds: int = DEFAULT_TTL_SECONDS) -> int:
    """Delete all media and URL jobs older than ttl_seconds from memory.

    Args:
        ttl_seconds: Expiration threshold in seconds (defaults to 1800 / 30 minutes).

    Returns:
        Total number of expired jobs removed.
    """
    now = time.time()

    expired_job_ids = [
        job_id
        for job_id, job in _jobs.items()
        if now - job.created_at > ttl_seconds
    ]
    for job_id in expired_job_ids:
        _jobs.pop(job_id, None)

    expired_url_ids = [
        url_id
        for url_id, job in _url_jobs.items()
        if now - job.created_at > ttl_seconds
    ]
    for url_id in expired_url_ids:
        _url_jobs.pop(url_id, None)

    return len(expired_job_ids) + len(expired_url_ids)
