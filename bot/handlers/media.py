"""Handlers for incoming media files and action menu callbacks."""

from dataclasses import dataclass
import html

from aiogram import F, Router
from aiogram.types import CallbackQuery, Message

from bot.config import MAX_DOWNLOAD_SIZE_BYTES, MAX_DOWNLOAD_SIZE_MB
from bot.keyboards.inline import MediaActionCallback, build_media_actions_keyboard
from bot.services.job_store import MediaType, create_job, get_job

router = Router(name="media")


@dataclass(slots=True)
class ExtractedMedia:
    """Normalized metadata extracted from a Telegram media message."""

    file_id: str
    file_name: str
    media_type: MediaType
    type_label: str
    file_size: int


def _format_file_size(size_bytes: int) -> str:
    """Format a byte count into a concise Russian human-readable string."""
    if size_bytes <= 0:
        return "неизвестен"
    if size_bytes < 1024:
        return f"{size_bytes} Б"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} КБ"
    return f"{size_bytes / (1024 * 1024):.2f} МБ"


def _extract_media(message: Message) -> ExtractedMedia | None:
    """Extract normalized media metadata from supported Telegram message types.

    Checks animation before document because Telegram attaches both attributes
    to GIF / animation updates.
    """
    if message.video is not None:
        return ExtractedMedia(
            file_id=message.video.file_id,
            file_name=message.video.file_name or "video.mp4",
            media_type="video",
            type_label="Видео",
            file_size=message.video.file_size or 0,
        )

    if message.video_note is not None:
        return ExtractedMedia(
            file_id=message.video_note.file_id,
            file_name="video_note.mp4",
            media_type="video",
            type_label="Кружок",
            file_size=message.video_note.file_size or 0,
        )

    if message.animation is not None:
        return ExtractedMedia(
            file_id=message.animation.file_id,
            file_name=message.animation.file_name or "animation.mp4",
            media_type="video",
            type_label="GIF / Анимация",
            file_size=message.animation.file_size or 0,
        )

    if message.audio is not None:
        return ExtractedMedia(
            file_id=message.audio.file_id,
            file_name=message.audio.file_name or "audio.mp3",
            media_type="audio",
            type_label="Аудио",
            file_size=message.audio.file_size or 0,
        )

    if message.voice is not None:
        return ExtractedMedia(
            file_id=message.voice.file_id,
            file_name="voice.ogg",
            media_type="audio",
            type_label="Голосовое сообщение",
            file_size=message.voice.file_size or 0,
        )

    if message.document is not None:
        mime_type = (message.document.mime_type or "").lower()
        if mime_type.startswith("video/"):
            return ExtractedMedia(
                file_id=message.document.file_id,
                file_name=message.document.file_name or "video_file",
                media_type="video",
                type_label="Видео (файл)",
                file_size=message.document.file_size or 0,
            )
        if mime_type.startswith("audio/"):
            return ExtractedMedia(
                file_id=message.document.file_id,
                file_name=message.document.file_name or "audio_file",
                media_type="audio",
                type_label="Аудио (файл)",
                file_size=message.document.file_size or 0,
            )

    return None


@router.message(
    F.video | F.video_note | F.animation | F.audio | F.voice | F.document
)
async def handle_media_message(message: Message) -> None:
    """Validate incoming media, store a job, and reply with an action menu."""
    if message.from_user is None:
        return

    media = _extract_media(message)
    if media is None:
        await message.answer(
            "📄 Этот формат файла не поддерживается.\n"
            "Пожалуйста, пришлите видео или аудио файл (например, MP4, MOV, MP3, OGG, WAV)."
        )
        return

    if media.file_size > MAX_DOWNLOAD_SIZE_BYTES:
        size_text = _format_file_size(media.file_size)
        await message.answer(
            f"⚠️ Файл слишком большой ({size_text}).\n"
            f"Стандартный Telegram Bot API ограничивает загрузку до <b>{MAX_DOWNLOAD_SIZE_MB} МБ</b>.\n"
            "Пожалуйста, пришлите файл меньшего размера."
        )
        return

    job_id = create_job(
        user_id=message.from_user.id,
        file_id=media.file_id,
        file_name=media.file_name,
        media_type=media.media_type,
        file_size=media.file_size,
    )

    safe_name = html.escape(media.file_name)
    size_text = _format_file_size(media.file_size)
    keyboard = build_media_actions_keyboard(media_type=media.media_type, job_id=job_id)

    await message.answer(
        f"📁 <b>Файл:</b> {safe_name}\n"
        f"🎞 <b>Тип:</b> {media.type_label}\n"
        f"📦 <b>Размер:</b> {size_text}\n\n"
        "Выберите действие:",
        reply_markup=keyboard,
    )


@router.callback_query(MediaActionCallback.filter())
async def handle_media_action(
    callback: CallbackQuery,
    callback_data: MediaActionCallback,
) -> None:
    """Handle inline menu clicks (stub responses for the initial milestone)."""
    job = get_job(callback_data.job_id)
    if job is None:
        await callback.answer(
            "⏳ Задача устарела. Пожалуйста, пришлите файл заново.",
            show_alert=True,
        )
        return

    if job.user_id != callback.from_user.id:
        await callback.answer(
            "Эта кнопка принадлежит другому пользователю.",
            show_alert=True,
        )
        return

    await callback.answer("Скоро заработает!")
