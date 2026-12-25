"""Handlers for /start and /help commands."""

from aiogram import Router
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import Message

from bot.config import MAX_DOWNLOAD_SIZE_MB

router = Router(name="start")

WELCOME_TEXT = (
    "👋 Привет! Я — <b>Быстрый медиа-комбайн</b>.\n\n"
    "Вот что я умею:\n"
    "• 📉 Сжать видео\n"
    "• ⭕ Сделать видео-кружок\n"
    "• 🎵 Вытащить аудио в MP3\n"
    "• 🔄 Сменить формат видео или аудио\n"
    "• 💧 Добавить водяной знак\n\n"
    "Просто пришли мне видео, кружок, GIF, аудио, голосовое или файл.\n"
    f"⚠️ Лимит Telegram Bot API на загрузку — до <b>{MAX_DOWNLOAD_SIZE_MB} МБ</b>."
)


@router.message(StateFilter("*"), CommandStart())
async def handle_start(message: Message, state: FSMContext) -> None:
    """Reset any active FSM state and send the welcome overview on /start."""
    await state.clear()
    await message.answer(WELCOME_TEXT)


@router.message(StateFilter("*"), Command("help"))
async def handle_help(message: Message) -> None:
    """Send usage instructions on /help regardless of current FSM state."""
    await message.answer(WELCOME_TEXT)
