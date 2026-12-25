"""Asynchronous media processing engine built on ffmpeg and ffprobe."""

import asyncio
from collections.abc import Sequence
import json
import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_FFMPEG_TIMEOUT: int = 120
DEFAULT_FFPROBE_TIMEOUT: int = 30
VIDEO_NOTE_MAX_DURATION: int = 60
VIDEO_NOTE_SIZE: int = 480


class MediaProcessError(Exception):
    """User-facing error raised when media inspection or processing fails."""


def _parse_float(value: Any) -> float | None:
    """Safely parse a positive float from ffprobe JSON fields."""
    if value is None or value == "N/A":
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


async def _terminate_process(process: asyncio.subprocess.Process) -> None:
    """Forcefully terminate a timed-out subprocess and wait for cleanup."""
    if process.returncode is not None:
        return
    try:
        process.kill()
    except ProcessLookupError:
        pass
    await process.wait()


async def run_ffmpeg(
    args: Sequence[str],
    timeout: int = DEFAULT_FFMPEG_TIMEOUT,
) -> str:
    """Run ffmpeg asynchronously with an argument list and strict timeout.

    Args:
        args: Arguments to pass to ffmpeg (without the leading "ffmpeg" binary).
        timeout: Maximum execution time in seconds before killing the process.

    Returns:
        Decoded stderr output on success.

    Raises:
        MediaProcessError: On timeout, missing binary, or non-zero exit code.
    """
    str_args = [str(arg) for arg in args]
    if str_args and str_args[0] == "ffmpeg":
        str_args = str_args[1:]

    try:
        process = await asyncio.create_subprocess_exec(
            "ffmpeg",
            *str_args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        logger.error("ffmpeg binary not found: %s", exc)
        raise MediaProcessError("Не удалось запустить ffmpeg на сервере.") from exc

    try:
        _, stderr_bytes = await asyncio.wait_for(
            process.communicate(),
            timeout=timeout,
        )
    except TimeoutError as exc:
        await _terminate_process(process)
        logger.error("ffmpeg timed out after %ds | args=%s", timeout, str_args)
        raise MediaProcessError(
            "Обработка заняла слишком много времени. Попробуйте файл поменьше или покороче."
        ) from exc

    stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()

    if process.returncode != 0:
        logger.error(
            "ffmpeg failed with exit code %s | args=%s | stderr=%s",
            process.returncode,
            str_args,
            stderr_text,
        )
        raise MediaProcessError(
            "Не удалось обработать файл. Возможно, он повреждён или имеет неподдерживаемый формат."
        )

    return stderr_text


async def probe_media(
    file_path: Path | str,
    timeout: int = DEFAULT_FFPROBE_TIMEOUT,
) -> dict[str, Any]:
    """Inspect a media file using ffprobe and return basic metadata.

    Args:
        file_path: Path to the local media file.
        timeout: Maximum execution time in seconds.

    Returns:
        Dictionary with keys:
            - duration (float): Media duration in seconds (0.0 if unknown).
            - width (int): Video width in pixels (0 if no video stream).
            - height (int): Video height in pixels (0 if no video stream).
            - has_audio (bool): Whether at least one audio stream is present.

    Raises:
        MediaProcessError: If ffprobe fails, times out, or returns invalid JSON.
    """
    target = str(file_path)
    cmd = (
        "ffprobe",
        "-v", "error",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        target,
    )

    try:
        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        logger.error("ffprobe binary not found: %s", exc)
        raise MediaProcessError("Не удалось запустить ffprobe на сервере.") from exc

    try:
        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            process.communicate(),
            timeout=timeout,
        )
    except TimeoutError as exc:
        await _terminate_process(process)
        logger.error("ffprobe timed out after %ds | file=%s", timeout, target)
        raise MediaProcessError(
            "Не удалось проанализировать файл: превышено время ожидания."
        ) from exc

    stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()
    if process.returncode != 0:
        logger.error(
            "ffprobe failed with exit code %s | file=%s | stderr=%s",
            process.returncode,
            target,
            stderr_text,
        )
        raise MediaProcessError(
            "Не удалось прочитать метаданные файла. Возможно, он повреждён."
        )

    try:
        payload = json.loads(stdout_bytes.decode("utf-8", errors="replace"))
    except json.JSONDecodeError as exc:
        logger.error("ffprobe returned invalid JSON for %s: %s", target, exc)
        raise MediaProcessError("Не удалось распознать параметры медиафайла.") from exc

    streams: list[dict[str, Any]] = payload.get("streams") or []
    format_info: dict[str, Any] = payload.get("format") or {}

    duration = _parse_float(format_info.get("duration"))
    if duration is None:
        stream_durations = [
            parsed
            for stream in streams
            if (parsed := _parse_float(stream.get("duration"))) is not None
        ]
        duration = max(stream_durations) if stream_durations else 0.0

    video_streams = [s for s in streams if s.get("codec_type") == "video"]
    primary_video = next(
        (
            s
            for s in video_streams
            if not (s.get("disposition") or {}).get("attached_pic")
        ),
        video_streams[0] if video_streams else None,
    )

    width = int(primary_video.get("width") or 0) if primary_video else 0
    height = int(primary_video.get("height") or 0) if primary_video else 0
    has_audio = any(stream.get("codec_type") == "audio" for stream in streams)

    return {
        "duration": float(duration),
        "width": width,
        "height": height,
        "has_audio": has_audio,
    }


async def extract_mp3(
    input_path: Path | str,
    output_path: Path | str,
) -> Path:
    """Extract the audio track from a media file as high-quality VBR MP3.

    Args:
        input_path: Path to the source video/audio file.
        output_path: Destination path for the resulting .mp3 file.

    Returns:
        Path to the created MP3 file.

    Raises:
        MediaProcessError: If the source has no audio track or encoding fails.
    """
    src = Path(input_path)
    dst = Path(output_path)

    meta = await probe_media(src)
    if not meta["has_audio"]:
        raise MediaProcessError("В этом видео нет звуковой дорожки.")

    args = [
        "-y",
        "-i", str(src),
        "-vn",
        "-c:a", "libmp3lame",
        "-q:a", "2",
        str(dst),
    ]
    await run_ffmpeg(args)

    if not dst.exists() or dst.stat().st_size == 0:
        raise MediaProcessError("Не удалось создать MP3-файл.")

    return dst


async def convert_to_video_note(
    input_path: Path | str,
    output_path: Path | str,
) -> tuple[Path, int, bool]:
    """Convert a video into a square 480x480 Telegram video note (max 60 sec).

    Args:
        input_path: Path to the source video file.
        output_path: Destination path for the resulting .mp4 video note.

    Returns:
        Tuple of (output_path, duration_int, was_trimmed).

    Raises:
        MediaProcessError: If the input lacks video or encoding fails.
    """
    src = Path(input_path)
    dst = Path(output_path)

    meta = await probe_media(src)
    if meta["width"] <= 0 or meta["height"] <= 0:
        raise MediaProcessError("В этом файле нет видеодорожки.")

    raw_duration = float(meta["duration"])
    was_trimmed = raw_duration > VIDEO_NOTE_MAX_DURATION

    args: list[str] = [
        "-y",
        "-i", str(src),
    ]

    # Enforce Telegram's 60-second video note ceiling (also guards unknown-duration inputs).
    if was_trimmed or raw_duration <= 0:
        args.extend(["-t", str(VIDEO_NOTE_MAX_DURATION)])

    args.extend([
        "-vf", "crop='min(iw,ih)':'min(iw,ih)',scale=480:480",
        "-c:v", "libx264",
        "-preset", "fast",
        "-crf", "26",
        "-pix_fmt", "yuv420p",
        "-threads", "2",
    ])

    if meta["has_audio"]:
        args.extend(["-c:a", "aac", "-b:a", "128k"])
    else:
        args.append("-an")

    args.extend([
        "-movflags", "+faststart",
        str(dst),
    ])

    await run_ffmpeg(args)

    if not dst.exists() or dst.stat().st_size == 0:
        raise MediaProcessError("Не удалось создать видео-кружок.")

    if was_trimmed:
        duration_int = VIDEO_NOTE_MAX_DURATION
    elif raw_duration > 0:
        duration_int = max(1, min(VIDEO_NOTE_MAX_DURATION, int(round(raw_duration))))
    else:
        duration_int = 1
        try:
            out_meta = await probe_media(dst)
            out_duration = float(out_meta["duration"])
            if out_duration > 0:
                duration_int = max(
                    1,
                    min(VIDEO_NOTE_MAX_DURATION, int(round(out_duration))),
                )
        except MediaProcessError:
            logger.warning("Could not re-probe duration for video note: %s", dst)

    return dst, duration_int, was_trimmed
