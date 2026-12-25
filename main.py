"""Entrypoint for the Fast Media Combiner Telegram bot."""

import asyncio
import logging
import sys

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage

from bot.config import BOT_TOKEN, TEMP_DIR
from bot.handlers import create_root_router
from bot.utils.checks import check_ffmpeg, reset_temp_dir

logger = logging.getLogger(__name__)


def _configure_logging() -> None:
    """Configure application-wide console logging."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        stream=sys.stdout,
    )


async def _on_startup(bot: Bot) -> None:
    """Log confirmation once the bot is initialized and polling starts."""
    bot_info = await bot.get_me()
    logger.info(
        "Bot @%s (id=%s) successfully started. Polling is running...",
        bot_info.username,
        bot_info.id,
    )


async def _on_shutdown() -> None:
    """Log graceful shutdown."""
    logger.info("Bot polling stopped.")


async def run_bot() -> None:
    """Run startup checks and start Telegram long polling."""
    try:
        check_ffmpeg()
    except RuntimeError as exc:
        logger.error("Startup check failed: %s", exc)
        sys.exit(1)

    temp_path = reset_temp_dir(TEMP_DIR)
    logger.info("Temporary directory cleaned and ready: %s", temp_path.resolve())

    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dispatcher = Dispatcher(storage=MemoryStorage())
    dispatcher.include_router(create_root_router())
    dispatcher.startup.register(_on_startup)
    dispatcher.shutdown.register(_on_shutdown)

    try:
        await bot.delete_webhook(drop_pending_updates=True)
        logger.info("Starting bot polling...")
        await dispatcher.start_polling(bot)
    finally:
        await bot.session.close()


def main() -> None:
    """CLI entrypoint."""
    _configure_logging()
    try:
        asyncio.run(run_bot())
    except KeyboardInterrupt:
        logger.info("Bot stopped by keyboard interrupt.")


if __name__ == "__main__":
    main()
