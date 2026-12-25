"""Entrypoint for the Fast Media Combiner Telegram bot."""

import asyncio
import contextlib
import logging
import sys

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import ErrorEvent

from bot.config import BOT_TOKEN, MAX_CONCURRENT_JOBS, TEMP_DIR
from bot.handlers import create_root_router
from bot.services.downloader import log_downloader_diagnostics
from bot.services.job_store import cleanup_expired
from bot.utils.checks import check_ffmpeg, reset_temp_dir

logger = logging.getLogger(__name__)

JOB_CLEANUP_INTERVAL_SECONDS: int = 600  # 10 minutes


def _configure_logging() -> None:
    """Configure application-wide console logging with timestamp and level."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )


async def _periodic_job_cleanup() -> None:
    """Background loop purging expired jobs from memory every 10 minutes."""
    while True:
        await asyncio.sleep(JOB_CLEANUP_INTERVAL_SECONDS)
        try:
            removed = cleanup_expired()
            if removed > 0:
                logger.info("Removed %d expired job(s) from job_store.", removed)
        except Exception:
            logger.exception("Unexpected error during periodic job_store cleanup.")


async def _on_error(event: ErrorEvent) -> bool:
    """Global dispatcher error handler so unhandled exceptions never crash polling."""
    update_id = event.update.update_id if event.update is not None else "unknown"
    logger.error(
        "Unhandled exception while processing update %s: %s",
        update_id,
        event.exception,
        exc_info=event.exception,
    )

    if event.update is not None and event.update.callback_query is not None:
        try:
            await event.update.callback_query.answer(
                "Сталася внутрішня помилка. Спробуйте ще раз.",
                show_alert=True,
            )
        except TelegramAPIError as exc:
            logger.debug("Could not answer callback in global error handler: %s", exc)

    return True


async def _on_startup(bot: Bot) -> None:
    """Log confirmation once the bot is initialized and polling starts."""
    bot_info = await bot.get_me()
    logger.info(
        "Bot @%s (id=%s) successfully started (MAX_CONCURRENT_JOBS=%d). Polling is running...",
        bot_info.username,
        bot_info.id,
        MAX_CONCURRENT_JOBS,
    )


async def _on_shutdown() -> None:
    """Log graceful shutdown."""
    logger.info("Bot polling stopped.")


async def run_bot() -> None:
    """Run startup checks, start periodic cleanup, and launch long polling."""
    try:
        check_ffmpeg()
    except RuntimeError as exc:
        logger.error("Startup check failed: %s", exc)
        sys.exit(1)

    temp_path = reset_temp_dir(TEMP_DIR)
    logger.info("Temporary directory cleaned and ready: %s", temp_path.resolve())
    await log_downloader_diagnostics()

    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dispatcher = Dispatcher(storage=MemoryStorage())
    dispatcher.include_router(create_root_router())
    dispatcher.errors.register(_on_error)
    dispatcher.startup.register(_on_startup)
    dispatcher.shutdown.register(_on_shutdown)

    cleanup_task: asyncio.Task[None] | None = None
    try:
        await bot.delete_webhook(drop_pending_updates=True)
        cleanup_task = asyncio.create_task(
            _periodic_job_cleanup(),
            name="job_store_cleanup",
        )
        logger.info("Starting bot polling...")
        await dispatcher.start_polling(bot)
    finally:
        if cleanup_task is not None:
            cleanup_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await cleanup_task
            logger.info("Background job cleanup task stopped.")
        await bot.session.close()
        logger.info("Bot HTTP session closed.")


def main() -> None:
    """CLI entrypoint."""
    _configure_logging()
    try:
        asyncio.run(run_bot())
    except KeyboardInterrupt:
        logger.info("Bot stopped by keyboard interrupt.")


if __name__ == "__main__":
    main()
