"""Handlers for automatic URL detection and downloading video, audio, or circle notes."""

import html
import logging
from pathlib import Path
import re
import shutil
import time
from uuid import uuid4

from aiogram import Bot, Router
from aiogram.enums import ChatAction
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import BaseFilter, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
)

from bot.config import (
    MAX_DOWNLOAD_SIZE_BYTES,
    MAX_UPLOAD_SIZE_BYTES,
    MAX_UPLOAD_SIZE_MB,
    TEMP_DIR,
)
from bot.keyboards.inline import (
    DownloadCancelCallback,
    DownloadChoiceCallback,
    build_download_choice_keyboard,
    build_media_actions_keyboard,
)
from bot.services.downloader import (
    DownloadError,
    UrlValidationError,
    download_media,
    validate_url,
)
from bot.services.job_store import (
    create_job,
    create_url_job,
    delete_url_job,
    get_url_job,
)
from bot.services.limiter import (
    acquire_processing_slot,
    release_user_lock,
    try_acquire_user_lock,
)
from bot.services.media_processor import (
    VIDEO_NOTE_SIZE,
    MediaProcessError,
    convert_to_video_note,
    probe_media,
)
from bot.utils.formatting import build_output_filename, format_file_size

logger = logging.getLogger(__name__)

router = Router(name="download")

VALID_DOWNLOAD_MODES: frozenset[str] = frozenset({"video", "audio", "circle"})
_URL_REGEX = re.compile(r"https?://\S+", re.IGNORECASE)
_NO_PREVIEW = LinkPreviewOptions(is_disabled=True)


def _strip_trailing_punctuation(raw_url: str) -> str:
    """Trim sentence punctuation attached to the end of an inline URL."""
    url = raw_url.strip()
    while url:
        if url[-1] in ".,!?;:\"'»]>":
            url = url[:-1]
        elif url[-1] == ")" and url.count(")") > url.count("("):
            url = url[:-1]
        else:
            break
    return url


def _extract_first_url(message: Message) -> str | None:
    """Extract the first http:// or https:// URL from message text or entities.

    Inspects only message.text (ignoring captions on media messages so media
    uploads stay handled by bot/handlers/media.py).
    """
    text = message.text
    if not text:
        return None

    if message.entities:
        for entity in message.entities:
            if entity.type == "text_link" and entity.url:
                candidate = _strip_trailing_punctuation(entity.url)
                if candidate.lower().startswith(("http://", "https://")):
                    return candidate
            elif entity.type == "url":
                raw = entity.extract_from(text)
                candidate = _strip_trailing_punctuation(raw)
                if candidate.lower().startswith(("http://", "https://")):
                    return candidate

    match = _URL_REGEX.search(text)
    if match:
        candidate = _strip_trailing_punctuation(match.group(0))
        if candidate.lower().startswith(("http://", "https://")):
            return candidate

    return None


class ContainsUrlFilter(BaseFilter):
    """Match non-command text messages that contain an http:// or https:// URL."""

    async def __call__(self, message: Message) -> dict[str, str] | bool:
        if not message.text or message.text.startswith("/"):
            return False
        extracted = _extract_first_url(message)
        if extracted is None:
            return False
        return {"extracted_url": extracted}


def _format_url_preview(url: str, max_length: int = 80) -> str:
    """Shorten long URLs for compact display in the format selection card."""
    if len(url) <= max_length:
        return url
    return url[: max_length - 3] + "..."


async def _safe_edit_text(
    message: Message,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    """Update a message while safely ignoring 'message is not modified' errors."""
    try:
        await message.edit_text(
            text,
            reply_markup=reply_markup,
            link_preview_options=_NO_PREVIEW,
        )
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


@router.message(StateFilter("*"), ContainsUrlFilter())
async def handle_url_message(
    message: Message,
    state: FSMContext,
    extracted_url: str,
) -> None:
    """Detect any http/https link in text, reset active FSM, and show 2x2 menu."""
    if message.from_user is None:
        return

    await state.clear()

    try:
        clean_url = validate_url(extracted_url)
    except UrlValidationError as exc:
        await message.answer(
            f"⚠️ {html.escape(str(exc))}",
            link_preview_options=_NO_PREVIEW,
        )
        return

    url_id = create_url_job(user_id=message.from_user.id, url=clean_url)
    preview = html.escape(_format_url_preview(clean_url))

    await message.answer(
        f"🔗 <b>Посилання прийнято:</b>\n<code>{preview}</code>\n\n"
        "Оберіть формат:",
        reply_markup=build_download_choice_keyboard(url_id),
        link_preview_options=_NO_PREVIEW,
    )


@router.callback_query(DownloadCancelCallback.filter())
async def handle_download_cancel(
    callback: CallbackQuery,
    callback_data: DownloadCancelCallback,
    state: FSMContext,
) -> None:
    """Cancel format choice, remove stored URL job, and clear buttons."""
    url_job = get_url_job(callback_data.url_id)
    if url_job is not None and url_job.user_id != callback.from_user.id:
        await _safe_answer_callback(
            callback,
            "Ця кнопка належить іншому користувачу.",
            show_alert=True,
        )
        return

    delete_url_job(callback_data.url_id)
    await state.clear()

    if isinstance(callback.message, Message):
        await _safe_edit_text(callback.message, "❌ Скасовано.")
    await _safe_answer_callback(callback, "Скасовано")


@router.callback_query(DownloadChoiceCallback.filter())
async def handle_download_choice(
    callback: CallbackQuery,
    callback_data: DownloadChoiceCallback,
    state: FSMContext,
) -> None:
    """Execute Video (MP4), Audio (MP3), or Video Note (Circle) download from a URL."""
    url_job = get_url_job(callback_data.url_id)
    if url_job is None:
        await _safe_answer_callback(
            callback,
            "⏳ Посилання застаріло. Будь ласка, надішліть його ще раз.",
            show_alert=True,
        )
        if isinstance(callback.message, Message):
            await _safe_edit_text(
                callback.message,
                "⏳ Посилання застаріло. Будь ласка, надішліть його ще раз.",
            )
        return

    if url_job.user_id != callback.from_user.id:
        await _safe_answer_callback(
            callback,
            "Ця кнопка належить іншому користувачу.",
            show_alert=True,
        )
        return

    mode = callback_data.mode
    if mode not in VALID_DOWNLOAD_MODES:
        await _safe_answer_callback(
            callback,
            "Невідомий формат завантаження.",
            show_alert=True,
        )
        return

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

    await state.clear()

    message = callback.message
    bot = callback.bot
    task_dir = Path(TEMP_DIR) / uuid4().hex
    status_message: Message | None = None
    started_at = time.monotonic()

    initial_status = (
        "⬇️ Завантажую відео..."
        if mode in ("video", "circle")
        else "⬇️ Завантажую аудіо..."
    )

    logger.info(
        "Task started | user_id=%s | url_id=%s | operation=download:%s",
        user_id,
        url_job.url_id,
        mode,
    )

    try:
        await _safe_answer_callback(callback)
        status_message = await message.answer(initial_status)

        async def _notify_queued() -> None:
            logger.info(
                "Task queued | user_id=%s | url_id=%s | operation=download:%s",
                user_id,
                url_job.url_id,
                mode,
            )
            if status_message is not None:
                await _safe_edit_text(status_message, "⏳ У черзі...")

        async with acquire_processing_slot(on_queued=_notify_queued) as was_queued:
            if was_queued:
                await _safe_edit_text(status_message, initial_status)

            task_dir.mkdir(parents=True, exist_ok=True)

            if mode == "video":
                await _safe_send_chat_action(bot, message.chat.id, ChatAction.UPLOAD_VIDEO)
                downloaded = await download_media(url_job.url, task_dir, mode="video")

                await _safe_edit_text(status_message, "📤 Надсилаю...")
                await _safe_send_chat_action(bot, message.chat.id, ChatAction.UPLOAD_VIDEO)

                width = 0
                height = 0
                duration_int = 0
                try:
                    meta = await probe_media(downloaded.path)
                    width = int(meta["width"])
                    height = int(meta["height"])
                    raw_duration = float(meta["duration"])
                    if raw_duration > 0:
                        duration_int = max(1, int(round(raw_duration)))
                except MediaProcessError:
                    logger.warning("Could not probe downloaded video: %s", downloaded.path)

                video_ext = downloaded.path.suffix or ".mp4"
                filename = build_output_filename(
                    downloaded.title or "video",
                    video_ext,
                    fallback_stem="video",
                )
                safe_title = html.escape(downloaded.title) if downloaded.title else ""
                caption = f"🎬 <b>{safe_title}</b>" if safe_title else None

                sent_message = await message.answer_video(
                    video=FSInputFile(downloaded.path, filename=filename),
                    caption=caption,
                    width=width or None,
                    height=height or None,
                    duration=duration_int or None,
                    supports_streaming=True,
                )

                # Bonus: if file fits Telegram's 20 MB bot download limit, attach processing menu.
                if downloaded.file_size <= MAX_DOWNLOAD_SIZE_BYTES:
                    tg_media = sent_message.video or sent_message.document
                    if tg_media is not None:
                        job_id = create_job(
                            user_id=user_id,
                            file_id=tg_media.file_id,
                            file_name=filename,
                            media_type="video",
                            file_size=tg_media.file_size or downloaded.file_size,
                            type_label="Відео",
                        )
                        await sent_message.reply(
                            "🛠 Можна одразу обробити це відео:",
                            reply_markup=build_media_actions_keyboard("video", job_id),
                        )

            elif mode == "audio":
                await _safe_send_chat_action(bot, message.chat.id, ChatAction.UPLOAD_DOCUMENT)
                downloaded = await download_media(url_job.url, task_dir, mode="audio")

                await _safe_edit_text(status_message, "📤 Надсилаю...")
                await _safe_send_chat_action(bot, message.chat.id, ChatAction.UPLOAD_DOCUMENT)

                duration_int = 0
                try:
                    meta = await probe_media(downloaded.path)
                    raw_duration = float(meta["duration"])
                    if raw_duration > 0:
                        duration_int = max(1, int(round(raw_duration)))
                except MediaProcessError:
                    logger.warning("Could not probe downloaded audio: %s", downloaded.path)

                filename = build_output_filename(
                    downloaded.title or "audio",
                    ".mp3",
                    fallback_stem="audio",
                )
                safe_title = html.escape(downloaded.title) if downloaded.title else ""
                caption = f"🎵 <b>{safe_title}</b>" if safe_title else None

                sent_message = await message.answer_audio(
                    audio=FSInputFile(downloaded.path, filename=filename),
                    caption=caption,
                    title=downloaded.title or Path(filename).stem,
                    duration=duration_int or None,
                )

                if downloaded.file_size <= MAX_DOWNLOAD_SIZE_BYTES:
                    tg_audio = sent_message.audio or sent_message.document
                    if tg_audio is not None:
                        job_id = create_job(
                            user_id=user_id,
                            file_id=tg_audio.file_id,
                            file_name=filename,
                            media_type="audio",
                            file_size=tg_audio.file_size or downloaded.file_size,
                            type_label="Аудіо",
                        )
                        await sent_message.reply(
                            "🛠 Можна одразу конвертувати це аудіо:",
                            reply_markup=build_media_actions_keyboard("audio", job_id),
                        )

            elif mode == "circle":
                await _safe_send_chat_action(bot, message.chat.id, ChatAction.RECORD_VIDEO_NOTE)
                downloaded = await download_media(url_job.url, task_dir, mode="video")

                await _safe_edit_text(status_message, "⚙️ Роблю кружечок...")
                await _safe_send_chat_action(bot, message.chat.id, ChatAction.RECORD_VIDEO_NOTE)

                circle_path, duration_int, was_trimmed = await convert_to_video_note(
                    downloaded.path,
                    task_dir / "video_note.mp4",
                )

                circle_size = circle_path.stat().st_size
                if circle_size >= MAX_UPLOAD_SIZE_BYTES:
                    raise MediaProcessError(
                        f"Підсумковий кружечок вийшов занадто великим ({format_file_size(circle_size)}). "
                        f"Ліміт Telegram на надсилання — {MAX_UPLOAD_SIZE_MB} МБ."
                    )

                await _safe_edit_text(status_message, "📤 Надсилаю...")
                await _safe_send_chat_action(bot, message.chat.id, ChatAction.RECORD_VIDEO_NOTE)

                await message.answer_video_note(
                    video_note=FSInputFile(circle_path),
                    length=VIDEO_NOTE_SIZE,
                    duration=duration_int,
                )

                if was_trimmed:
                    await message.answer(
                        "✂️ Відео було довшим за хвилину, тому його обрізано до 60 сек."
                    )

        await _finish_status_message(status_message)
        elapsed = time.monotonic() - started_at
        logger.info(
            "Task finished | user_id=%s | url_id=%s | operation=download:%s | elapsed=%.2fs",
            user_id,
            url_job.url_id,
            mode,
            elapsed,
        )
    except (DownloadError, MediaProcessError) as exc:
        elapsed = time.monotonic() - started_at
        logger.exception(
            "Task failed (%s) | user_id=%s | url_id=%s | operation=download:%s | elapsed=%.2fs",
            type(exc).__name__,
            user_id,
            url_job.url_id,
            mode,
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
            "Task failed (TelegramAPIError) | user_id=%s | url_id=%s | operation=download:%s | elapsed=%.2fs",
            user_id,
            url_job.url_id,
            mode,
            elapsed,
        )
        if status_message is not None:
            await _safe_edit_text(
                status_message,
                "❌ Помилка Telegram під час надсилання файлу. Спробуйте ще раз.",
            )
    except Exception:
        elapsed = time.monotonic() - started_at
        logger.exception(
            "Task failed (unexpected error) | user_id=%s | url_id=%s | operation=download:%s | elapsed=%.2fs",
            user_id,
            url_job.url_id,
            mode,
            elapsed,
        )
        if status_message is not None:
            await _safe_edit_text(
                status_message,
                "❌ Сталася непередбачена помилка під час обробки. Спробуйте пізніше.",
            )
    finally:
        shutil.rmtree(task_dir, ignore_errors=True)
        release_user_lock(user_id)
