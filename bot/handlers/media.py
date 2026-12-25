"""Handlers for incoming media files, submenus, watermark FSM, and processing pipelines."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import html
import logging
from pathlib import Path
import shutil
import time
from uuid import uuid4

from aiogram import Bot, F, Router
from aiogram.enums import ChatAction
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, FSInputFile, InlineKeyboardMarkup, Message

from bot.config import (
    MAX_DOWNLOAD_SIZE_BYTES,
    MAX_DOWNLOAD_SIZE_MB,
    MAX_UPLOAD_SIZE_BYTES,
    MAX_UPLOAD_SIZE_MB,
    TEMP_DIR,
)
from bot.keyboards.inline import (
    CompressCallback,
    FormatCallback,
    MediaActionCallback,
    WatermarkCancelCallback,
    WatermarkPositionCallback,
    build_compress_keyboard,
    build_format_keyboard,
    build_media_actions_keyboard,
    build_watermark_cancel_keyboard,
    build_watermark_position_keyboard,
)
from bot.services.job_store import MediaJob, MediaType, create_job, get_job
from bot.services.limiter import (
    acquire_processing_slot,
    is_user_busy,
    release_user_lock,
    try_acquire_user_lock,
)
from bot.services.media_processor import (
    COMPRESSION_PRESETS,
    GIF_MAX_DURATION,
    VIDEO_NOTE_SIZE,
    WATERMARK_MAX_LENGTH,
    WATERMARK_MIN_LENGTH,
    WATERMARK_POSITIONS,
    MediaProcessError,
    add_watermark,
    compress_video,
    convert_audio_format,
    convert_to_video_note,
    convert_video_to_gif,
    convert_video_to_mp4,
    convert_video_to_webm,
    extract_mp3,
)
from bot.states.watermark import WatermarkStates
from bot.utils.formatting import build_output_filename, format_file_size

logger = logging.getLogger(__name__)

router = Router(name="media")

VIDEO_FORMAT_TARGETS: frozenset[str] = frozenset({"mp4", "gif", "webm"})
AUDIO_FORMAT_TARGETS: frozenset[str] = frozenset({"mp3", "ogg", "wav"})

TaskWorker = Callable[[Bot, Message, Message, MediaJob, Path, Path], Awaitable[None]]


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
            type_label="Відео",
            file_size=message.video.file_size or 0,
        )

    if message.video_note is not None:
        return ExtractedMedia(
            file_id=message.video_note.file_id,
            file_name="video_note.mp4",
            media_type="video",
            type_label="Кружечок",
            file_size=message.video_note.file_size or 0,
        )

    if message.animation is not None:
        return ExtractedMedia(
            file_id=message.animation.file_id,
            file_name=message.animation.file_name or "animation.mp4",
            media_type="video",
            type_label="GIF / Анімація",
            file_size=message.animation.file_size or 0,
        )

    if message.audio is not None:
        return ExtractedMedia(
            file_id=message.audio.file_id,
            file_name=message.audio.file_name or "audio.mp3",
            media_type="audio",
            type_label="Аудіо",
            file_size=message.audio.file_size or 0,
        )

    if message.voice is not None:
        return ExtractedMedia(
            file_id=message.voice.file_id,
            file_name="voice.ogg",
            media_type="audio",
            type_label="Голосове повідомлення",
            file_size=message.voice.file_size or 0,
        )

    if message.document is not None:
        mime_type = (message.document.mime_type or "").lower()
        if mime_type.startswith("video/"):
            return ExtractedMedia(
                file_id=message.document.file_id,
                file_name=message.document.file_name or "video_file",
                media_type="video",
                type_label="Відео (файл)",
                file_size=message.document.file_size or 0,
            )
        if mime_type.startswith("audio/"):
            return ExtractedMedia(
                file_id=message.document.file_id,
                file_name=message.document.file_name or "audio_file",
                media_type="audio",
                type_label="Аудіо (файл)",
                file_size=message.document.file_size or 0,
            )

    return None


def _build_main_menu_text(job: MediaJob) -> str:
    """Format the main file summary shown above the top-level action menu."""
    safe_name = html.escape(job.file_name)
    size_text = format_file_size(job.file_size)
    type_label = job.type_label or ("Відео" if job.media_type == "video" else "Аудіо")
    return (
        f"📁 <b>Файл:</b> {safe_name}\n"
        f"🎞 <b>Тип:</b> {type_label}\n"
        f"📦 <b>Розмір:</b> {size_text}\n\n"
        "Оберіть дію:"
    )


async def _safe_edit_text(
    message: Message,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    """Update a message while safely ignoring 'message is not modified' errors."""
    try:
        await message.edit_text(text, reply_markup=reply_markup)
    except TelegramBadRequest as exc:
        if "message is not modified" in str(exc).lower():
            logger.debug("Message text unchanged, skipping edit.")
        else:
            logger.warning("Failed to edit message: %s", exc)


async def _safe_answer_callback(
    callback: CallbackQuery,
    text: str | None = None,
    show_alert: bool = False,
) -> None:
    """Acknowledge a callback query without failing if the query already expired."""
    try:
        await callback.answer(text=text, show_alert=show_alert)
    except TelegramBadRequest as exc:
        logger.debug("Ignoring expired callback answer error: %s", exc)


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


async def _resolve_callback_job(
    callback: CallbackQuery,
    job_id: str,
) -> MediaJob | None:
    """Validate that a callback refers to an active job owned by the caller."""
    job = get_job(job_id)
    if job is None:
        await _safe_answer_callback(
            callback,
            "⏳ Завдання застаріло. Будь ласка, надішліть файл ще раз.",
            show_alert=True,
        )
        if isinstance(callback.message, Message):
            await _safe_edit_text(
                callback.message,
                "⏳ Завдання застаріло. Будь ласка, надішліть файл ще раз.",
            )
        return None

    if job.user_id != callback.from_user.id:
        await _safe_answer_callback(
            callback,
            "Ця кнопка належить іншому користувачу.",
            show_alert=True,
        )
        return None

    return job


async def _download_job_file(bot: Bot, job: MediaJob, task_dir: Path) -> Path:
    """Download a job's source media from Telegram into the isolated task directory."""
    try:
        tg_file = await bot.get_file(job.file_id)
    except TelegramBadRequest as exc:
        logger.warning("Telegram rejected get_file for job %s: %s", job.job_id, exc)
        raise MediaProcessError(
            f"Не вдалося завантажити файл із Telegram. Переконайтеся, що він не більший за {MAX_DOWNLOAD_SIZE_MB} МБ."
        ) from exc

    if not tg_file.file_path:
        raise MediaProcessError("Telegram не повернув посилання для завантаження файлу.")

    raw_ext = Path(job.file_name).suffix or Path(tg_file.file_path).suffix or ".bin"
    if len(raw_ext) <= 10 and raw_ext.startswith(".") and raw_ext[1:].isalnum():
        ext = raw_ext.lower()
    else:
        ext = ".bin"

    input_path = task_dir / f"input{ext}"
    await bot.download_file(tg_file.file_path, destination=input_path)

    if not input_path.exists() or input_path.stat().st_size == 0:
        raise MediaProcessError("Завантажений файл виявився порожнім.")

    return input_path


def _ensure_within_upload_limit(file_path: Path) -> int:
    """Validate output file size against Telegram's upload limit and return byte size."""
    output_size = file_path.stat().st_size
    if output_size >= MAX_UPLOAD_SIZE_BYTES:
        raise MediaProcessError(
            f"Підсумковий файл вийшов занадто великим ({format_file_size(output_size)}). "
            f"Ліміт Telegram на надсилання — {MAX_UPLOAD_SIZE_MB} МБ."
        )
    return output_size


async def _run_processing_pipeline(
    callback: CallbackQuery,
    job: MediaJob,
    task_name: str,
    worker: TaskWorker,
) -> None:
    """Execute download -> process -> upload with per-user lock and global semaphore."""
    if not isinstance(callback.message, Message) or callback.bot is None:
        await _safe_answer_callback(
            callback,
            "Не вдалося обробити повідомлення.",
            show_alert=True,
        )
        return

    user_id = callback.from_user.id
    if not try_acquire_user_lock(user_id):
        await _safe_answer_callback(
            callback,
            "Дочекайтеся завершення поточної обробки!",
            show_alert=True,
        )
        return

    message = callback.message
    bot = callback.bot
    task_dir = Path(TEMP_DIR) / uuid4().hex
    status_message: Message | None = None
    started_at = time.monotonic()

    logger.info(
        "Task started | user_id=%s | job_id=%s | operation=%s",
        user_id,
        job.job_id,
        task_name,
    )

    try:
        await _safe_answer_callback(callback)
        status_message = await message.answer("⏳ Завантажую файл...")

        async def _notify_queued() -> None:
            logger.info(
                "Task queued | user_id=%s | job_id=%s | operation=%s",
                user_id,
                job.job_id,
                task_name,
            )
            if status_message is not None:
                await _safe_edit_text(
                    status_message,
                    "⏳ Сервер зайнятий, ваше завдання в черзі...",
                )

        async with acquire_processing_slot(on_queued=_notify_queued) as was_queued:
            if was_queued:
                await _safe_edit_text(status_message, "⏳ Завантажую файл...")

            task_dir.mkdir(parents=True, exist_ok=True)
            input_path = await _download_job_file(bot, job, task_dir)
            await worker(bot, message, status_message, job, input_path, task_dir)

        await _finish_status_message(status_message)
        elapsed = time.monotonic() - started_at
        logger.info(
            "Task finished | user_id=%s | job_id=%s | operation=%s | elapsed=%.2fs",
            user_id,
            job.job_id,
            task_name,
            elapsed,
        )
    except MediaProcessError as exc:
        elapsed = time.monotonic() - started_at
        logger.exception(
            "Task failed (MediaProcessError) | user_id=%s | job_id=%s | operation=%s | elapsed=%.2fs",
            user_id,
            job.job_id,
            task_name,
            elapsed,
        )
        safe_error = html.escape(str(exc))
        if status_message is not None:
            await _safe_edit_text(status_message, f"❌ {safe_error}")
        else:
            await message.answer(f"❌ {safe_error}")
    except TelegramAPIError:
        elapsed = time.monotonic() - started_at
        logger.exception(
            "Task failed (TelegramAPIError) | user_id=%s | job_id=%s | operation=%s | elapsed=%.2fs",
            user_id,
            job.job_id,
            task_name,
            elapsed,
        )
        if status_message is not None:
            await _safe_edit_text(
                status_message,
                "❌ Помилка Telegram під час завантаження або надсилання файлу. Спробуйте ще раз.",
            )
    except Exception:
        elapsed = time.monotonic() - started_at
        logger.exception(
            "Task failed (unexpected error) | user_id=%s | job_id=%s | operation=%s | elapsed=%.2fs",
            user_id,
            job.job_id,
            task_name,
            elapsed,
        )
        if status_message is not None:
            await _safe_edit_text(
                status_message,
                "❌ Сталася непередбачена помилка під час обробки файлу. Спробуйте пізніше.",
            )
    finally:
        shutil.rmtree(task_dir, ignore_errors=True)
        release_user_lock(user_id)


async def _process_mp3(
    bot: Bot,
    message: Message,
    status_message: Message,
    job: MediaJob,
    input_path: Path,
    task_dir: Path,
) -> None:
    """Run MP3 extraction, validate size, and upload the audio track."""
    await _safe_edit_text(status_message, "⚙️ Обробляю...")
    await _safe_send_chat_action(bot, message.chat.id, ChatAction.UPLOAD_DOCUMENT)

    output_path = task_dir / "output.mp3"
    await extract_mp3(input_path, output_path)
    _ensure_within_upload_limit(output_path)

    await _safe_edit_text(status_message, "📤 Надсилаю результат...")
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
    job: MediaJob,
    input_path: Path,
    task_dir: Path,
) -> None:
    """Run video note conversion, validate size, and upload the circular video."""
    del job
    await _safe_edit_text(status_message, "⚙️ Обробляю...")
    await _safe_send_chat_action(bot, message.chat.id, ChatAction.RECORD_VIDEO_NOTE)

    output_path = task_dir / "video_note.mp4"
    result_path, duration_int, was_trimmed = await convert_to_video_note(
        input_path,
        output_path,
    )
    _ensure_within_upload_limit(result_path)

    await _safe_edit_text(status_message, "📤 Надсилаю результат...")
    await _safe_send_chat_action(bot, message.chat.id, ChatAction.RECORD_VIDEO_NOTE)

    await message.answer_video_note(
        video_note=FSInputFile(result_path),
        length=VIDEO_NOTE_SIZE,
        duration=duration_int,
    )

    if was_trimmed:
        await message.answer(
            "✂️ Відео було довшим за хвилину, тому його обрізано до 60 сек."
        )


def _make_compress_worker(preset_key: str) -> TaskWorker:
    """Create a pipeline worker for a specific compression preset."""

    async def _worker(
        bot: Bot,
        message: Message,
        status_message: Message,
        job: MediaJob,
        input_path: Path,
        task_dir: Path,
    ) -> None:
        await _safe_edit_text(status_message, "⚙️ Стискаю відео...")
        await _safe_send_chat_action(bot, message.chat.id, ChatAction.UPLOAD_VIDEO)

        original_size = input_path.stat().st_size
        output_path = task_dir / "compressed.mp4"
        encoded = await compress_video(input_path, output_path, preset_key)
        compressed_size = _ensure_within_upload_limit(encoded.path)

        if compressed_size < original_size and original_size > 0:
            reduction_pct = round((original_size - compressed_size) / original_size * 100)
            if reduction_pct > 0:
                caption = (
                    f"✅ Стиснуто: {format_file_size(original_size)} → "
                    f"{format_file_size(compressed_size)} (-{reduction_pct}%)"
                )
            else:
                caption = "Відео вже добре стиснуте, помітно зменшити розмір не вдалося."
        else:
            caption = "Відео вже добре стиснуте, помітно зменшити розмір не вдалося."

        await _safe_edit_text(status_message, "📤 Надсилаю результат...")
        await _safe_send_chat_action(bot, message.chat.id, ChatAction.UPLOAD_VIDEO)

        video_filename = build_output_filename(
            job.file_name,
            ".mp4",
            fallback_stem="video",
        )
        await message.answer_video(
            video=FSInputFile(encoded.path, filename=video_filename),
            caption=caption,
            width=encoded.width or None,
            height=encoded.height or None,
            duration=encoded.duration or None,
            supports_streaming=True,
        )

    return _worker


def _make_format_worker(target: str) -> TaskWorker:
    """Create a pipeline worker for a target video or audio format."""

    async def _worker(
        bot: Bot,
        message: Message,
        status_message: Message,
        job: MediaJob,
        input_path: Path,
        task_dir: Path,
    ) -> None:
        await _safe_edit_text(status_message, "⚙️ Обробляю...")

        if job.media_type == "video":
            if target == "mp4":
                await _safe_send_chat_action(bot, message.chat.id, ChatAction.UPLOAD_VIDEO)
                encoded = await convert_video_to_mp4(input_path, task_dir / "output.mp4")
                _ensure_within_upload_limit(encoded.path)

                await _safe_edit_text(status_message, "📤 Надсилаю результат...")
                await _safe_send_chat_action(bot, message.chat.id, ChatAction.UPLOAD_VIDEO)

                out_name = build_output_filename(job.file_name, ".mp4", fallback_stem="video")
                await message.answer_video(
                    video=FSInputFile(encoded.path, filename=out_name),
                    width=encoded.width or None,
                    height=encoded.height or None,
                    duration=encoded.duration or None,
                    supports_streaming=True,
                )
                return

            if target == "gif":
                await _safe_send_chat_action(bot, message.chat.id, ChatAction.UPLOAD_VIDEO)
                gif_path, was_trimmed = await convert_video_to_gif(
                    input_path,
                    task_dir / "output.gif",
                )
                _ensure_within_upload_limit(gif_path)

                await _safe_edit_text(status_message, "📤 Надсилаю результат...")
                await _safe_send_chat_action(bot, message.chat.id, ChatAction.UPLOAD_VIDEO)

                out_name = build_output_filename(job.file_name, ".gif", fallback_stem="animation")
                caption = (
                    f"✂️ Відео було довшим за {GIF_MAX_DURATION} сек, тому GIF обрізано до {GIF_MAX_DURATION} сек."
                    if was_trimmed
                    else None
                )
                await message.answer_animation(
                    animation=FSInputFile(gif_path, filename=out_name),
                    caption=caption,
                )
                return

            if target == "webm":
                await _safe_send_chat_action(bot, message.chat.id, ChatAction.UPLOAD_DOCUMENT)
                webm_path = await convert_video_to_webm(input_path, task_dir / "output.webm")
                _ensure_within_upload_limit(webm_path)

                await _safe_edit_text(status_message, "📤 Надсилаю результат...")
                await _safe_send_chat_action(bot, message.chat.id, ChatAction.UPLOAD_DOCUMENT)

                out_name = build_output_filename(job.file_name, ".webm", fallback_stem="video")
                await message.answer_document(
                    document=FSInputFile(webm_path, filename=out_name),
                )
                return

        if job.media_type == "audio":
            if target == "mp3":
                await _safe_send_chat_action(bot, message.chat.id, ChatAction.UPLOAD_DOCUMENT)
                out_path, duration_int = await convert_audio_format(
                    input_path,
                    task_dir / "output.mp3",
                    "mp3",
                )
                _ensure_within_upload_limit(out_path)

                await _safe_edit_text(status_message, "📤 Надсилаю результат...")
                await _safe_send_chat_action(bot, message.chat.id, ChatAction.UPLOAD_DOCUMENT)

                out_name = build_output_filename(job.file_name, ".mp3", fallback_stem="audio")
                await message.answer_audio(
                    audio=FSInputFile(out_path, filename=out_name),
                    title=Path(out_name).stem,
                    duration=duration_int or None,
                )
                return

            if target == "ogg":
                await _safe_send_chat_action(bot, message.chat.id, ChatAction.RECORD_VOICE)
                out_path, duration_int = await convert_audio_format(
                    input_path,
                    task_dir / "voice.ogg",
                    "ogg",
                )
                _ensure_within_upload_limit(out_path)

                await _safe_edit_text(status_message, "📤 Надсилаю результат...")
                await _safe_send_chat_action(bot, message.chat.id, ChatAction.UPLOAD_VOICE)

                out_name = build_output_filename(job.file_name, ".ogg", fallback_stem="voice")
                await message.answer_voice(
                    voice=FSInputFile(out_path, filename=out_name),
                    duration=duration_int or None,
                )
                return

            if target == "wav":
                await _safe_send_chat_action(bot, message.chat.id, ChatAction.UPLOAD_DOCUMENT)
                out_path, _ = await convert_audio_format(
                    input_path,
                    task_dir / "output.wav",
                    "wav",
                )
                _ensure_within_upload_limit(out_path)

                await _safe_edit_text(status_message, "📤 Надсилаю результат...")
                await _safe_send_chat_action(bot, message.chat.id, ChatAction.UPLOAD_DOCUMENT)

                out_name = build_output_filename(job.file_name, ".wav", fallback_stem="audio")
                await message.answer_document(
                    document=FSInputFile(out_path, filename=out_name),
                )
                return

        raise MediaProcessError("Непідтримуваний формат конвертації.")

    return _worker


def _make_watermark_worker(watermark_text: str, position: str) -> TaskWorker:
    """Create a pipeline worker that overlays a PNG watermark onto a video."""

    async def _worker(
        bot: Bot,
        message: Message,
        status_message: Message,
        job: MediaJob,
        input_path: Path,
        task_dir: Path,
    ) -> None:
        await _safe_edit_text(status_message, "⚙️ Накладаю водяний знак...")
        await _safe_send_chat_action(bot, message.chat.id, ChatAction.UPLOAD_VIDEO)

        output_path = task_dir / "watermarked.mp4"
        encoded = await add_watermark(input_path, output_path, watermark_text, position)
        _ensure_within_upload_limit(encoded.path)

        await _safe_edit_text(status_message, "📤 Надсилаю результат...")
        await _safe_send_chat_action(bot, message.chat.id, ChatAction.UPLOAD_VIDEO)

        video_filename = build_output_filename(
            job.file_name,
            ".mp4",
            fallback_stem="watermarked",
        )
        await message.answer_video(
            video=FSInputFile(encoded.path, filename=video_filename),
            width=encoded.width or None,
            height=encoded.height or None,
            duration=encoded.duration or None,
            supports_streaming=True,
        )

    return _worker


@router.message(
    StateFilter("*"),
    F.video | F.video_note | F.animation | F.audio | F.voice | F.document,
)
async def handle_media_message(message: Message, state: FSMContext) -> None:
    """Validate incoming media, reset any active FSM, store a job, and show action menu."""
    if message.from_user is None:
        return

    await state.clear()

    media = _extract_media(message)
    if media is None:
        await message.answer(
            "📄 Цей формат файлу не підтримується.\n"
            "Будь ласка, надішліть відео- або аудіофайл (наприклад, MP4, MOV, MP3, OGG, WAV)."
        )
        return

    if media.file_size > MAX_DOWNLOAD_SIZE_BYTES:
        size_text = format_file_size(media.file_size)
        await message.answer(
            f"⚠️ Файл занадто великий ({size_text}).\n"
            f"Стандартний Telegram Bot API обмежує завантаження до <b>{MAX_DOWNLOAD_SIZE_MB} МБ</b>.\n"
            "Будь ласка, надішліть файл меншого розміру."
        )
        return

    job_id = create_job(
        user_id=message.from_user.id,
        file_id=media.file_id,
        file_name=media.file_name,
        media_type=media.media_type,
        file_size=media.file_size,
        type_label=media.type_label,
    )
    job = get_job(job_id)
    if job is None:
        return

    keyboard = build_media_actions_keyboard(media_type=job.media_type, job_id=job.job_id)
    await message.answer(_build_main_menu_text(job), reply_markup=keyboard)


@router.message(Command("cancel"), StateFilter(WatermarkStates))
async def handle_watermark_cancel_command(message: Message, state: FSMContext) -> None:
    """Allow cancelling the watermark flow with /cancel as well as the inline button."""
    await state.clear()
    await message.answer("❌ Додавання водяного знака скасовано.")


@router.message(WatermarkStates.waiting_for_text)
async def handle_watermark_text_input(message: Message, state: FSMContext) -> None:
    """Validate watermark text (1..40 chars) and prompt for watermark placement."""
    data = await state.get_data()
    job_id = data.get("job_id")
    job = get_job(job_id) if isinstance(job_id, str) else None
    if job is None:
        await state.clear()
        await message.answer(
            "⏳ Завдання застаріло. Будь ласка, надішліть файл ще раз."
        )
        return

    if not message.text:
        await message.answer(
            f"⚠️ Будь ласка, надішліть текст водяного знака "
            f"(від {WATERMARK_MIN_LENGTH} до {WATERMARK_MAX_LENGTH} символів).",
            reply_markup=build_watermark_cancel_keyboard(job.job_id),
        )
        return

    cleaned_text = " ".join(message.text.split())
    if len(cleaned_text) < WATERMARK_MIN_LENGTH:
        await message.answer(
            f"⚠️ Текст не може бути порожнім. Введіть від {WATERMARK_MIN_LENGTH} "
            f"до {WATERMARK_MAX_LENGTH} символів:",
            reply_markup=build_watermark_cancel_keyboard(job.job_id),
        )
        return

    if len(cleaned_text) > WATERMARK_MAX_LENGTH:
        await message.answer(
            f"⚠️ Текст занадто довгий ({len(cleaned_text)} симв.). "
            f"Максимум — {WATERMARK_MAX_LENGTH} символів. Надішліть коротший варіант:",
            reply_markup=build_watermark_cancel_keyboard(job.job_id),
        )
        return

    await state.update_data(watermark_text=cleaned_text)
    await state.set_state(WatermarkStates.waiting_for_position)

    await message.answer(
        f"💧 Текст водяного знака: <code>{html.escape(cleaned_text)}</code>\n\n"
        "Оберіть позицію на відео:",
        reply_markup=build_watermark_position_keyboard(job.job_id),
    )


@router.callback_query(WatermarkCancelCallback.filter())
async def handle_watermark_cancel(
    callback: CallbackQuery,
    state: FSMContext,
) -> None:
    """Cancel the watermark FSM flow and clear state."""
    await state.clear()
    if isinstance(callback.message, Message):
        await _safe_edit_text(
            callback.message,
            "❌ Додавання водяного знака скасовано.",
        )
    await _safe_answer_callback(callback, "Скасовано")


@router.callback_query(WatermarkPositionCallback.filter())
async def handle_watermark_position(
    callback: CallbackQuery,
    callback_data: WatermarkPositionCallback,
    state: FSMContext,
) -> None:
    """Start watermark rendering once the user selects placement."""
    job = await _resolve_callback_job(callback, callback_data.job_id)
    if job is None:
        await state.clear()
        return

    if job.media_type != "video":
        await state.clear()
        await _safe_answer_callback(
            callback,
            "Водяний знак доступний лише для відео.",
            show_alert=True,
        )
        return

    position = callback_data.position
    if position not in WATERMARK_POSITIONS:
        await _safe_answer_callback(
            callback,
            "Невідома позиція водяного знака.",
            show_alert=True,
        )
        return

    data = await state.get_data()
    watermark_text = data.get("watermark_text")
    stored_job_id = data.get("job_id")
    if not isinstance(watermark_text, str) or stored_job_id != job.job_id:
        await state.clear()
        await _safe_answer_callback(
            callback,
            "⏳ Сесія водяного знака застаріла. Натисніть «💧 Водяний знак» ще раз.",
            show_alert=True,
        )
        return

    if is_user_busy(callback.from_user.id):
        await _safe_answer_callback(
            callback,
            "Дочекайтеся завершення поточної обробки!",
            show_alert=True,
        )
        return

    await state.clear()
    if isinstance(callback.message, Message):
        await _safe_edit_text(
            callback.message,
            f"💧 Водяний знак: <code>{html.escape(watermark_text)}</code>",
        )

    await _run_processing_pipeline(
        callback,
        job,
        f"watermark:{position}",
        _make_watermark_worker(watermark_text, position),
    )


@router.callback_query(MediaActionCallback.filter())
async def handle_media_action(
    callback: CallbackQuery,
    callback_data: MediaActionCallback,
    state: FSMContext,
) -> None:
    """Dispatch top-level action menu buttons and Back navigation."""
    job = await _resolve_callback_job(callback, callback_data.job_id)
    if job is None:
        return

    action = callback_data.action

    if action == "back":
        await state.clear()
        if isinstance(callback.message, Message):
            await _safe_edit_text(
                callback.message,
                _build_main_menu_text(job),
                reply_markup=build_media_actions_keyboard(job.media_type, job.job_id),
            )
        await _safe_answer_callback(callback)
        return

    if action == "compress":
        if job.media_type != "video":
            await _safe_answer_callback(
                callback,
                "Стиснення доступне лише для відео.",
                show_alert=True,
            )
            return
        await state.clear()
        if isinstance(callback.message, Message):
            safe_name = html.escape(job.file_name)
            size_text = format_file_size(job.file_size)
            await _safe_edit_text(
                callback.message,
                f"📉 <b>Стиснення відео</b>\n"
                f"📁 {safe_name} ({size_text})\n\n"
                "Оберіть ступінь стиснення:",
                reply_markup=build_compress_keyboard(job.job_id),
            )
        await _safe_answer_callback(callback)
        return

    if action == "format":
        await state.clear()
        if isinstance(callback.message, Message):
            safe_name = html.escape(job.file_name)
            size_text = format_file_size(job.file_size)
            heading = (
                "🔄 <b>Конвертація відео</b>"
                if job.media_type == "video"
                else "🔄 <b>Конвертація аудіо</b>"
            )
            await _safe_edit_text(
                callback.message,
                f"{heading}\n"
                f"📁 {safe_name} ({size_text})\n\n"
                "Оберіть цільовий формат:",
                reply_markup=build_format_keyboard(job.media_type, job.job_id),
            )
        await _safe_answer_callback(callback)
        return

    if action == "watermark":
        if job.media_type != "video":
            await _safe_answer_callback(
                callback,
                "Водяний знак доступний лише для відео.",
                show_alert=True,
            )
            return
        if is_user_busy(callback.from_user.id):
            await _safe_answer_callback(
                callback,
                "Дочекайтеся завершення поточної обробки!",
                show_alert=True,
            )
            return

        await state.set_state(WatermarkStates.waiting_for_text)
        await state.update_data(job_id=job.job_id)
        await _safe_answer_callback(callback)

        if isinstance(callback.message, Message):
            await callback.message.answer(
                f"💧 Введіть текст водяного знака "
                f"(від {WATERMARK_MIN_LENGTH} до {WATERMARK_MAX_LENGTH} символів, "
                "підтримуються кирилиця та латиниця):",
                reply_markup=build_watermark_cancel_keyboard(job.job_id),
            )
        return

    if action == "mp3":
        await state.clear()
        await _run_processing_pipeline(callback, job, "mp3", _process_mp3)
        return

    if action == "circle":
        await state.clear()
        await _run_processing_pipeline(callback, job, "circle", _process_video_note)
        return

    await _safe_answer_callback(callback, "Невідома дія.", show_alert=True)


@router.callback_query(CompressCallback.filter())
async def handle_compress_action(
    callback: CallbackQuery,
    callback_data: CompressCallback,
    state: FSMContext,
) -> None:
    """Handle compression preset selection from the Compress submenu."""
    job = await _resolve_callback_job(callback, callback_data.job_id)
    if job is None:
        return

    if job.media_type != "video":
        await _safe_answer_callback(
            callback,
            "Стиснення доступне лише для відео.",
            show_alert=True,
        )
        return

    preset_key = callback_data.preset
    if preset_key not in COMPRESSION_PRESETS:
        await _safe_answer_callback(
            callback,
            "Невідомий пресет стиснення.",
            show_alert=True,
        )
        return

    await state.clear()
    await _run_processing_pipeline(
        callback,
        job,
        f"compress:{preset_key}",
        _make_compress_worker(preset_key),
    )


@router.callback_query(FormatCallback.filter())
async def handle_format_action(
    callback: CallbackQuery,
    callback_data: FormatCallback,
    state: FSMContext,
) -> None:
    """Handle target format selection from the Format submenu."""
    job = await _resolve_callback_job(callback, callback_data.job_id)
    if job is None:
        return

    target = callback_data.target
    valid_targets = (
        VIDEO_FORMAT_TARGETS if job.media_type == "video" else AUDIO_FORMAT_TARGETS
    )
    if target not in valid_targets:
        await _safe_answer_callback(
            callback,
            "Цей формат недоступний для цього файлу.",
            show_alert=True,
        )
        return

    await state.clear()
    await _run_processing_pipeline(
        callback,
        job,
        f"format:{target}",
        _make_format_worker(target),
    )


@router.callback_query()
async def handle_unknown_callback(callback: CallbackQuery) -> None:
    """Safely close any stale or unrecognized callback query."""
    await _safe_answer_callback(
        callback,
        "⏳ Кнопка застаріла. Будь ласка, надішліть файл ще раз.",
        show_alert=True,
    )
