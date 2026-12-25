"""Typed CallbackData and inline keyboards for media actions, submenus, and downloads."""

from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.services.job_store import MediaType


class StartActionCallback(CallbackData, prefix="start"):
    """Typed callback payload for buttons shown on /start and /help."""

    action: str


class DownloadChoiceCallback(CallbackData, prefix="dl"):
    """Typed callback payload for choosing Video (MP4) or Audio (MP3) for a URL."""

    mode: str
    url_id: str


class DownloadCancelCallback(CallbackData, prefix="dlc"):
    """Typed callback payload for cancelling URL download input or format choice."""

    action: str = "cancel"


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


def build_start_keyboard() -> InlineKeyboardMarkup:
    """Build the inline keyboard attached to /start and /help messages."""
    builder = InlineKeyboardBuilder()
    builder.button(
        text="🔗 Завантажити за посиланням",
        callback_data=StartActionCallback(action="download_url"),
    )
    builder.adjust(1)
    return builder.as_markup()


def build_download_cancel_keyboard() -> InlineKeyboardMarkup:
    """Build a single Cancel button shown while awaiting a URL."""
    builder = InlineKeyboardBuilder()
    builder.button(
        text="❌ Скасувати",
        callback_data=DownloadCancelCallback(),
    )
    builder.adjust(1)
    return builder.as_markup()


def build_download_choice_keyboard(url_id: str) -> InlineKeyboardMarkup:
    """Build the Video / Audio / Cancel selection menu for a validated URL."""
    builder = InlineKeyboardBuilder()
    builder.button(
        text="🎬 Відео (MP4)",
        callback_data=DownloadChoiceCallback(mode="video", url_id=url_id),
    )
    builder.button(
        text="🎵 Аудіо (MP3)",
        callback_data=DownloadChoiceCallback(mode="audio", url_id=url_id),
    )
    builder.button(
        text="❌ Скасувати",
        callback_data=DownloadCancelCallback(),
    )
    builder.adjust(2, 1)
    return builder.as_markup()


def build_media_actions_keyboard(
    media_type: MediaType,
    job_id: str,
) -> InlineKeyboardMarkup:
    """Build the top-level inline action menu tailored to the uploaded media type."""
    builder = InlineKeyboardBuilder()

    if media_type == "video":
        buttons = (
            ("📉 Стиснути", "compress"),
            ("⭕ У кружечок", "circle"),
            ("🎵 У MP3", "mp3"),
            ("🔄 Формат", "format"),
            ("💧 Водяний знак", "watermark"),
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
        ("🟢 Легке (720p, якість)", "light"),
        ("🟡 Середнє (720p, баланс)", "medium"),
        ("🔴 Сильне (480p, мін. вага)", "strong"),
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
            ("MP4 (універсальний)", "mp4"),
            ("GIF (до 15 сек)", "gif"),
            ("WebM", "webm"),
        )
    else:
        targets = (
            ("MP3", "mp3"),
            ("Голосове (OGG)", "ogg"),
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
        text="❌ Скасувати",
        callback_data=WatermarkCancelCallback(job_id=job_id),
    )
    builder.adjust(1)
    return builder.as_markup()


def build_watermark_position_keyboard(job_id: str) -> InlineKeyboardMarkup:
    """Build the 5-position watermark placement picker plus Cancel."""
    builder = InlineKeyboardBuilder()

    positions = (
        ("↖️ Верх-ліво", "top_left"),
        ("↗️ Верх-право", "top_right"),
        ("↙️ Низ-ліво", "bottom_left"),
        ("↘️ Низ-право", "bottom_right"),
        ("🎯 По центру", "center"),
    )
    for text, position in positions:
        builder.button(
            text=text,
            callback_data=WatermarkPositionCallback(position=position, job_id=job_id),
        )

    builder.button(
        text="❌ Скасувати",
        callback_data=WatermarkCancelCallback(job_id=job_id),
    )
    builder.adjust(2, 2, 1, 1)
    return builder.as_markup()
