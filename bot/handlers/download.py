"""Handlers for downloading video and audio from URLs via yt-dlp."""

import html
import logging
from pathlib import Path
import shutil
import time
from typing import cast
from uuid import uuid4

from aiogram import Bot, F, Router
from aiogram.enums import ChatAction
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, FSInputFile, InlineKeyboardMarkup, Message

from bot.config import MAX_DOWNLOAD_SIZE_BYTES, TEMP_DIR
from bot.keyboards.inline import (
    DownloadCancelCallback,
    DownloadChoiceCallback,
    StartActionCallback,
    build_download_cancel_keyboard,
    build_download_choice_keyboard,
    build_media_actions_keyboard,
)
from bot.services.downloader import (
    DownloadError,
    DownloadMode,
    UrlValidationError,
    download_media,
    validate_url,
)
from bot.services.job_store import create_job, create_url_job, get_url_job
from bot.services.limiter import (
    acquire_processing_slot,
    release_user_lock,
    try_acquire_user_lock,
)
from bot.services.media_processor import MediaProcessError, probe_media
from bot.states.download import DownloadStates
from bot.utils.formatting import build_output_filename

logger = logging.getLogger(__name__)

router = Router(name="download")

VALID_DOWNLOAD_MODES: frozenset[str] = frozenset({"video", "audio"})


def _looks_like_url(text: str | None) -> bool:
    """Return True when message text starts with http:// or https://."""
    if not text:
        return False
    return text.lstrip().lower().startswith(("http://", "https://"))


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


@router.callback_query(StartActionCallback.filter(F.action == "download_url"))
async def handle_start_download_button(
    callback: CallbackQuery,
    state: FSMContext,
) -> None:
    """Enter URL input FSM state when user clicks 'Download by link'."""
    await state.set_state(DownloadStates.waiting_for_url)
    await _safe_answer_callback(callback)

    if isinstance(callback.message, Message):
        await callback.message.answer(
            "🔗 Надішліть посилання на відео або аудіо "
            "(YouTube, TikTok, Instagram, X/Twitter тощо):",
            reply_markup=build_download_cancel_keyboard(),
        )


@router.callback_query(DownloadCancelCallback.filter())
async def handle_download_cancel(
    callback: CallbackQuery,
    state: FSMContext,
) -> None:
    """Cancel URL input or download choice and reset FSM."""
    await state.clear()
    if isinstance(callback.message, Message):
        await _safe_edit_text(
            callback.message,
            "❌ Завантаження за посиланням скасовано.",
        )
    await _safe_answer_callback(callback, "Скасовано")


@router.message(Command("cancel"), StateFilter(DownloadStates))
async def handle_download_cancel_command(message: Message, state: FSMContext) -> None:
    """Allow cancelling URL input with /cancel."""
    await state.clear()
    await message.answer("❌ Завантаження за посиланням скасовано.")


@router.message(StateFilter("*"), F.text, F.text.func(_looks_like_url))
async def handle_url_message(message: Message, state: FSMContext) -> None:
    """Accept any direct http:// or https:// message, resetting any prior FSM."""
    if message.from_user is None or not message.text:
        return

    await state.clear()

    try:
        clean_url = validate_url(message.text)
    except UrlValidationError as exc:
        await message.answer(f"⚠️ {html.escape(str(exc))}")
        return

    url_id = create_url_job(user_id=message.from_user.id, url=clean_url)
    preview = html.escape(_format_url_preview(clean_url))

    await message.answer(
        f"🔗 <b>Посилання прийнято:</b>\n<code>{preview}</code>\n\n"
        "Оберіть формат завантаження:",
        reply_markup=build_download_choice_keyboard(url_id),
    )


@router.message(
    DownloadStates.waiting_for_url,
    ~(F.video | F.video_note | F.animation | F.audio | F.voice | F.document),
)
async def handle_invalid_url_input(message: Message) -> None:
    """Prompt the user again if non-URL text or other content was sent in waiting_for_url."""
    await message.answer(
        "⚠️ Будь ласка, надішліть коректне посилання, яке починається з "
        "<code>http://</code> або <code>https://</code> (без пробілів).",
        reply_markup=build_download_cancel_keyboard(),
    )


@router.callback_query(DownloadChoiceCallback.filter())
async def handle_download_choice(
    callback: CallbackQuery,
    callback_data: DownloadChoiceCallback,
    state: FSMContext,
) -> None:
    """Download media from a stored URL with limiter protection and optional post-menu."""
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

    if callback_data.mode not in VALID_DOWNLOAD_MODES:
        await _safe_answer_callback(callback, "Невідомий формат завантаження.", show_alert=True)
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

    mode = cast(DownloadMode, callback_data.mode)
    message = callback.message
    bot = callback.bot
    task_dir = Path(TEMP_DIR) / uuid4().hex
    status_message: Message | None = None
    started_at = time.monotonic()

    logger.info(
        "Task started | user_id=%s | url_id=%s | operation=download:%s",
        user_id,
        url_job.url_id,
        mode,
    )

    try:
        await _safe_answer_callback(callback)
        status_message = await message.answer("⬇️ Завантажую...")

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
                await _safe_edit_text(status_message, "⬇️ Завантажую...")

            chat_action = (
                ChatAction.UPLOAD_VIDEO if mode == "video" else ChatAction.UPLOAD_DOCUMENT
            )
            await _safe_send_chat_action(bot, message.chat.id, chat_action)

            task_dir.mkdir(parents=True, exist_ok=True)
            downloaded = await download_media(url_job.url, task_dir, mode=mode)

            await _safe_edit_text(status_message, "📤 Надсилаю...")
            await _safe_send_chat_action(bot, message.chat.id, chat_action)

            safe_title = html.escape(downloaded.title) if downloaded.title else ""

            if mode == "video":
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
            else:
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

        await _finish_status_message(status_message)
        elapsed = time.monotonic() - started_at
        logger.info(
            "Task finished | user_id=%s | url_id=%s | operation=download:%s | elapsed=%.2fs",
            user_id,
            url_job.url_id,
            mode,
            elapsed,
        )
    except DownloadError as exc:
        elapsed = time.monotonic() - started_at
        logger.exception(
            "Task failed (DownloadError) | user_id=%s | url_id=%s | operation=download:%s | elapsed=%.2fs",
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
                "❌ Сталася непередбачена помилка під час завантаження. Спробуйте пізніше.",
            )
    finally:
        shutil.rmtree(task_dir, ignore_errors=True)
        release_user_lock(user_id)
