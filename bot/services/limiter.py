"""Concurrency protection: global ffmpeg semaphore queue and per-user lock."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from bot.config import MAX_CONCURRENT_JOBS

_ffmpeg_semaphore = asyncio.Semaphore(MAX_CONCURRENT_JOBS)
_active_users: set[int] = set()


def is_user_busy(user_id: int) -> bool:
    """Return True if the user already has a media job in progress."""
    return user_id in _active_users


def try_acquire_user_lock(user_id: int) -> bool:
    """Attempt to mark a user as active; returns False if already busy."""
    if user_id in _active_users:
        return False
    _active_users.add(user_id)
    return True


def release_user_lock(user_id: int) -> None:
    """Release the per-user active task lock (safe to call in finally)."""
    _active_users.discard(user_id)


@asynccontextmanager
async def acquire_processing_slot(
    on_queued: Callable[[], Awaitable[None]] | None = None,
) -> AsyncIterator[bool]:
    """Acquire a global ffmpeg execution slot protected by MAX_CONCURRENT_JOBS.

    If all slots are currently taken, invokes on_queued() before waiting.

    Yields:
        True if the caller had to wait in the queue, False if a slot was free immediately.
    """
    was_queued = _ffmpeg_semaphore.locked()
    if was_queued and on_queued is not None:
        await on_queued()

    await _ffmpeg_semaphore.acquire()
    try:
        yield was_queued
    finally:
        _ffmpeg_semaphore.release()
