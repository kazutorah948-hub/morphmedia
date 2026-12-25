"""Handlers for incoming media files and action menu callbacks."""

from dataclasses import dataclass
import html
import logging
from pathlib import Path
import shutil
from uuid import uuid4

from aiogram import Bot, F, Router
from aiogram.enums import ChatAction
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import CallbackQuery, FSInputFile, Message

from bot.config import (
    MAX_DOWNLOAD_SIZE_BYTES,
    MAX_DOWNLOAD_SIZE_MB,
    MAX_UPLOAD_SIZE_BYTES,
    MAX_UPLOAD_SIZE_MB,
    TEMP_DIR,
)
from bot.keyboards.inline import MediaActionCallback, build_media_actions_keyboard
from bot.services.job_store import MediaJob, MediaType, create_job, get_job
from bot.services.media_processor import (
    VIDEO_NOTE_SIZE,
    MediaProcessError,
    convert_to_video_note,
    extract_mp3,
)
from bot.utils.formatting import build_output_filename, format_file_size

logger = logging.getLogger(__name__)

router = Router(name="media")

IMPLEMENTED_ACTIONS: frozenset[str] = frozenset({"mp3", "circle"})
_active_tasks: set[tuple[str, str]] = set()


@dataclass(slots=True)
class ExtractedMedia:
    """Normalized metadata extracted from a Telegram media message."""

    file_id: str
    file_name: str
    media_type: MediaType
    type_label: str
    file_size: int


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


async def _safe_edit_text(message: Message, text: str) -> None:
    """Update a status message while ignoring benign Telegram edit errors."""
    try:
        await message.edit_text(text)
    except TelegramBadRequest as exc:
        logger.debug("Ignoring status edit error: %s", exc)


async def _safe_send_chat_action(bot: Bot, chat_id: int, action: ChatAction) -> None:
    """Send a Telegram chat action without failing the task on transient errors."""
    try:
        await bot.send_chat_action(chat_id=chat_id, action=action)
    except TelegramAPIError as exc:
        logger.debug("Ignoring send_chat_action error: %s", exc)


async def _finish_status_message(status_message: Message) -> None:
    """Delete the temporary progress message, falling back to a Done marker."""
    try:
        await status_message.delete()
    except TelegramAPIError:
        await _safe_edit_text(status_message, "✅ Готово!")


async def _download_job_file(bot: Bot, job: MediaJob, task_dir: Path) -> Path:
    """Download a job's source media from Telegram into the isolated task directory."""
    try:
        tg_file = await bot.get_file(job.file_id)
    except TelegramBadRequest as exc:
        logger.warning("Telegram rejected get_file for job %s: %s", job.job_id, exc)
        raise MediaProcessError(
            f"Не удалось скачать файл из Telegram. Убедитесь, что он не больше {MAX_DOWNLOAD_SIZE_MB} МБ."
        ) from exc

    if not tg_file.file_path:
        raise MediaProcessError("Telegram не вернул ссылку для скачивания файла.")

    raw_ext = Path(job.file_name).suffix or Path(tg_file.file_path).suffix or ".bin"
    if len(raw_ext) <= 10 and raw_ext.startswith(".") and raw_ext[1:].isalnum():
        ext = raw_ext.lower()
    else:
        ext = ".bin"

    input_path = task_dir / f"input{ext}"
    await bot.download_file(tg_file.file_path, destination=input_path)

    if not input_path.exists() or input_path.stat().st_size == 0:
        raise MediaProcessError("Скачанный файл оказался пустым.")

    return input_path


def _ensure_within_upload_limit(file_path: Path) -> None:
    """Validate that an output file fits within Telegram's upload size limit."""
    output_size = file_path.stat().st_size
    if output_size >= MAX_UPLOAD_SIZE_BYTES:
        raise MediaProcessError(
            f"Итоговый файл получился слишком большим ({format_file_size(output_size)}). "
            f"Лимит Telegram на отправку — {MAX_UPLOAD_SIZE_MB} МБ."
        )


async def _process_mp3(
    bot: Bot,
    message: Message,
    status_message: Message,
    job: MediaJob,
    input_path: Path,
    task_dir: Path,
) -> None:
    """Run MP3 extraction, validate size, and upload the audio track."""
    await _safe_edit_text(status_message, "⚙️ Обрабатываю...")
    await _safe_send_chat_action(bot, message.chat.id, ChatAction.UPLOAD_DOCUMENT)

    output_path = task_dir / "output.mp3"
    await extract_mp3(input_path, output_path)
    _ensure_within_upload_limit(output_path)

    await _safe_edit_text(status_message, "📤 Отправляю результат...")
    await _safe_send_chat_action(bot, message.chat.id, ChatAction.UPLOAD_DOCUMENT)

    audio_filename = build_output_filename(
        job.file_name,
        ".mp3",
        fallback_stem="audio",
    )
    await message.answer_audio(
        audio=FSInputFile(output_path, filename=audio_filename),
        title=Path(audio_filename).stem,
    )


async def _process_video_note(
    bot: Bot,
    message: Message,
    status_message: Message,
    input_path: Path,
    task_dir: Path,
) -> None:
    """Run video note conversion, validate size, and upload the circular video."""
    await _safe_edit_text(status_message, "⚙️ Обрабатываю...")
    await _safe_send_chat_action(bot, message.chat.id, ChatAction.RECORD_VIDEO_NOTE)

    output_path = task_dir / "video_note.mp4"
    result_path, duration_int, was_trimmed = await convert_to_video_note(
        input_path,
        output_path,
    )
    _ensure_within_upload_limit(result_path)

    await _safe_edit_text(status_message, "📤 Отправляю результат...")
    await _safe_send_chat_action(bot, message.chat.id, ChatAction.RECORD_VIDEO_NOTE)

    await message.answer_video_note(
        video_note=FSInputFile(result_path),
        length=VIDEO_NOTE_SIZE,
        duration=duration_int,
    )

    if was_trimmed:
        await message.answer(
            "✂️ Видео было длиннее минуты, поэтому оно обрезано до 60 сек."
        )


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
        size_text = format_file_size(media.file_size)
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
    size_text = format_file_size(media.file_size)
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
    """Dispatch inline menu clicks to the media processing pipeline."""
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

    action = callback_data.action
    if action not in IMPLEMENTED_ACTIONS:
        await callback.answer("Скоро заработает!")
        return

    if not isinstance(callback.message, Message) or callback.bot is None:
        await callback.answer("Не удалось обработать сообщение.", show_alert=True)
        return

    task_key = (job.job_id, action)
    if task_key in _active_tasks:
        await callback.answer("⏳ Эта операция уже выполняется...")
        return

    await callback.answer()
    _active_tasks.add(task_key)

    message = callback.message
    bot = callback.bot
    task_dir = Path(TEMP_DIR) / uuid4().hex
    status_message: Message | None = None

    try:
        status_message = await message.answer("⏳ Скачиваю файл...")
        task_dir.mkdir(parents=True, exist_ok=True)
        input_path = await _download_job_file(bot, job, task_dir)

        if action == "mp3":
            await _process_mp3(bot, message, status_message, job, input_path, task_dir)
        elif action == "circle":
            await _process_video_note(bot, message, status_message, input_path, task_dir)

        await _finish_status_message(status_message)
    except MediaProcessError as exc:
        if status_message is not None:
            await _safe_edit_text(status_message, f"❌ {exc}")
        else:
            await message.answer(f"❌ {exc}")
    except TelegramAPIError:
        logger.exception(
            "Telegram API error while running action=%s for job=%s",
            action,
            job.job_id,
        )
        if status_message is not None:
            await _safe_edit_text(
                status_message,
                "❌ Ошибка Telegram при загрузке или отправке файла. Попробуйте ещё раз.",
            )
    except Exception:
        logger.exception(
            "Unexpected error while running action=%s for job=%s",
            action,
            job.job_id,
        )
        if status_message is not None:
            await _safe_edit_text(
                status_message,
                "❌ Произошла непредвиденная ошибка при обработке файла. Попробуйте позже.",
            )
    finally:
        shutil.rmtree(task_dir, ignore_errors=True)
        _active_tasks.discard(task_key)
