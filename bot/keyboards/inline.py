"""Typed CallbackData and inline keyboards for media actions and submenus."""

from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.services.job_store import MediaType


class MediaActionCallback(CallbackData, prefix="media"):
    """Typed callback payload for main menu actions and back navigation."""

    action: str
    job_id: str


class CompressCallback(CallbackData, prefix="cmp"):
    """Typed callback payload for video compression presets."""

    preset: str
    job_id: str


class FormatCallback(CallbackData, prefix="fmt"):
    """Typed callback payload for video and audio format conversion targets."""

    target: str
    job_id: str


class WatermarkPositionCallback(CallbackData, prefix="wm"):
    """Typed callback payload for selecting watermark placement on a video."""

    position: str
    job_id: str


class WatermarkCancelCallback(CallbackData, prefix="wmc"):
    """Typed callback payload for cancelling the watermark FSM flow."""

    job_id: str


def build_media_actions_keyboard(
    media_type: MediaType,
    job_id: str,
) -> InlineKeyboardMarkup:
    """Build the top-level inline action menu tailored to the uploaded media type."""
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


def build_compress_keyboard(job_id: str) -> InlineKeyboardMarkup:
    """Build the video compression preset submenu with a Back button."""
    builder = InlineKeyboardBuilder()

    presets = (
        ("🟢 Лёгкое (720p, качество)", "light"),
        ("🟡 Среднее (720p, баланс)", "medium"),
        ("🔴 Сильное (480p, мин. вес)", "strong"),
    )
    for text, preset in presets:
        builder.button(
            text=text,
            callback_data=CompressCallback(preset=preset, job_id=job_id),
        )

    builder.button(
        text="⬅️ Назад",
        callback_data=MediaActionCallback(action="back", job_id=job_id),
    )
    builder.adjust(1)
    return builder.as_markup()


def build_format_keyboard(
    media_type: MediaType,
    job_id: str,
) -> InlineKeyboardMarkup:
    """Build the target format submenu for video or audio with a Back button."""
    builder = InlineKeyboardBuilder()

    if media_type == "video":
        targets = (
            ("MP4 (универсальный)", "mp4"),
            ("GIF (до 15 сек)", "gif"),
            ("WebM", "webm"),
        )
    else:
        targets = (
            ("MP3", "mp3"),
            ("Голосовое (OGG)", "ogg"),
            ("WAV", "wav"),
        )

    for text, target in targets:
        builder.button(
            text=text,
            callback_data=FormatCallback(target=target, job_id=job_id),
        )

    builder.button(
        text="⬅️ Назад",
        callback_data=MediaActionCallback(action="back", job_id=job_id),
    )
    builder.adjust(1)
    return builder.as_markup()


def build_watermark_cancel_keyboard(job_id: str) -> InlineKeyboardMarkup:
    """Build a single Cancel button shown while awaiting watermark text."""
    builder = InlineKeyboardBuilder()
    builder.button(
        text="❌ Отмена",
        callback_data=WatermarkCancelCallback(job_id=job_id),
    )
    builder.adjust(1)
    return builder.as_markup()


def build_watermark_position_keyboard(job_id: str) -> InlineKeyboardMarkup:
    """Build the 5-position watermark placement picker plus Cancel."""
    builder = InlineKeyboardBuilder()

    positions = (
        ("↖️ Верх-лево", "top_left"),
        ("↗️ Верх-право", "top_right"),
        ("↙️ Низ-лево", "bottom_left"),
        ("↘️ Низ-право", "bottom_right"),
        ("🎯 По центру", "center"),
    )
    for text, position in positions:
        builder.button(
            text=text,
            callback_data=WatermarkPositionCallback(position=position, job_id=job_id),
        )

    builder.button(
        text="❌ Отмена",
        callback_data=WatermarkCancelCallback(job_id=job_id),
    )
    builder.adjust(2, 2, 1, 1)
    return builder.as_markup()
