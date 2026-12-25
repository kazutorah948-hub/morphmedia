"""Typed CallbackData and inline keyboards for media actions."""

from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.services.job_store import MediaType


class MediaActionCallback(CallbackData, prefix="media"):
    """Typed callback payload for media processing menu buttons."""

    action: str
    job_id: str


def build_media_actions_keyboard(
    media_type: MediaType,
    job_id: str,
) -> InlineKeyboardMarkup:
    """Build an inline action menu tailored to the uploaded media type.

    Args:
        media_type: Either "video" or "audio".
        job_id: Short identifier of the job stored in job_store.

    Returns:
        InlineKeyboardMarkup with action buttons.
    """
    builder = InlineKeyboardBuilder()

    if media_type == "video":
        buttons = (
            ("📉 Сжать", "compress"),
            ("⭕ В кружок", "circle"),
            ("🎵 В MP3", "mp3"),
            ("🔄 Формат", "format"),
            ("💧 Водяной знак", "watermark"),
        )
        for text, action in buttons:
            builder.button(
                text=text,
                callback_data=MediaActionCallback(action=action, job_id=job_id),
            )
        builder.adjust(2, 2, 1)
    else:
        builder.button(
            text="🔄 Формат",
            callback_data=MediaActionCallback(action="format", job_id=job_id),
        )
        builder.adjust(1)

    return builder.as_markup()
