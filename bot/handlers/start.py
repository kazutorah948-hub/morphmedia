"""Handlers for /start and /help commands."""

from aiogram import Router
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import LinkPreviewOptions, Message

from bot.config import MAX_DOWNLOAD_SIZE_MB, MAX_UPLOAD_SIZE_MB

router = Router(name="start")

WELCOME_TEXT = (
    "👋 Привіт! Я — <b>Швидкий медіа-комбайн</b>.\n\n"
    "Ось що я вмію:\n"
    "• 🔗 Завантажувати відео (MP4), аудіо (MP3) або одразу робити кружечок за посиланням "
    "(YouTube, TikTok, Instagram, X/Twitter тощо)\n"
    "• 📉 Стиснути відео\n"
    "• ⭕ Зробити відео-кружечок\n"
    "• 🎵 Витягти аудіо у MP3\n"
    "• 🔄 Змінити формат відео або аудіо\n"
    "• 💧 Додати водяний знак\n\n"
    "Просто надішли мені файл або посилання.\n"
    f"⚠️ Ліміти Telegram Bot API: вхідні файли — до <b>{MAX_DOWNLOAD_SIZE_MB} МБ</b>, "
    f"завантаження за посиланням — до <b>{MAX_UPLOAD_SIZE_MB} МБ</b>."
)

_NO_PREVIEW = LinkPreviewOptions(is_disabled=True)


@router.message(StateFilter("*"), CommandStart())
async def handle_start(message: Message, state: FSMContext) -> None:
    """Reset any active FSM state and send the welcome overview on /start."""
    await state.clear()
    await message.answer(
        WELCOME_TEXT,
        reply_markup=None,
        link_preview_options=_NO_PREVIEW,
    )


@router.message(StateFilter("*"), Command("help"))
async def handle_help(message: Message) -> None:
    """Send usage instructions on /help regardless of current FSM state."""
    await message.answer(
        WELCOME_TEXT,
        reply_markup=None,
        link_preview_options=_NO_PREVIEW,
    )
