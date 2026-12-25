"""Asynchronous media processing engine built on ffmpeg and ffprobe."""

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
import json
import logging
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

logger = logging.getLogger(__name__)

DEFAULT_FFMPEG_TIMEOUT: int = 120
DEFAULT_FFPROBE_TIMEOUT: int = 30
VIDEO_NOTE_MAX_DURATION: int = 60
VIDEO_NOTE_SIZE: int = 480
GIF_MAX_DURATION: int = 15
GIF_FPS: int = 12
GIF_MAX_WIDTH: int = 480
WATERMARK_MIN_LENGTH: int = 1
WATERMARK_MAX_LENGTH: int = 40

MP4_COPY_SAFE_AUDIO_CODECS: frozenset[str] = frozenset({"aac", "mp3"})

WATERMARK_FONT_CANDIDATES: tuple[str, ...] = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
    "C:/Windows/Fonts/arial.ttf",
    "Arial.ttf",
)

WATERMARK_POSITIONS: dict[str, str] = {
    "top_left": "overlay=W*0.03:H*0.03",
    "top_right": "overlay=W-w-W*0.03:H*0.03",
    "bottom_left": "overlay=W*0.03:H-h-H*0.03",
    "bottom_right": "overlay=W-w-W*0.03:H-h-H*0.03",
    "center": "overlay=(W-w)/2:(H-h)/2",
}


class MediaProcessError(Exception):
    """User-facing error raised when media inspection or processing fails."""


class FFmpegTimeoutError(MediaProcessError):
    """Raised when ffmpeg exceeds its execution timeout."""


@dataclass(frozen=True, slots=True)
class CompressionPreset:
    """Video compression parameters for a single quality preset."""

    key: str
    max_side: int
    crf: int
    audio_bitrate: str


COMPRESSION_PRESETS: dict[str, CompressionPreset] = {
    "light": CompressionPreset(key="light", max_side=1280, crf=23, audio_bitrate="128k"),
    "medium": CompressionPreset(key="medium", max_side=1280, crf=28, audio_bitrate="96k"),
    "strong": CompressionPreset(key="strong", max_side=854, crf=32, audio_bitrate="64k"),
}


@dataclass(slots=True)
class EncodedVideo:
    """Encoded video file along with probed output dimensions and duration."""

    path: Path
    width: int
    height: int
    duration: int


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
        raise MediaProcessError("Не вдалося запустити ffmpeg на сервері.") from exc

    try:
        _, stderr_bytes = await asyncio.wait_for(
            process.communicate(),
            timeout=timeout,
        )
    except TimeoutError as exc:
        await _terminate_process(process)
        logger.error("ffmpeg timed out after %ds | args=%s", timeout, str_args)
        raise FFmpegTimeoutError(
            "Обробка тривала занадто довго. Спробуйте менший або коротший файл."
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
            "Не вдалося обробити файл. Можливо, він пошкоджений або має непідтримуваний формат."
        )

    return stderr_text


def _extract_rotation_degrees(video_stream: dict[str, Any]) -> int:
    """Return clockwise/counterclockwise rotation angle in degrees if present."""
    tags = video_stream.get("tags") or {}
    if "rotate" in tags:
        try:
            return int(float(tags["rotate"]))
        except (TypeError, ValueError):
            pass

    for side_data in video_stream.get("side_data_list") or []:
        if "rotation" in side_data:
            try:
                return int(float(side_data["rotation"]))
            except (TypeError, ValueError):
                pass

    return 0


async def _probe_raw(
    file_path: Path | str,
    timeout: int = DEFAULT_FFPROBE_TIMEOUT,
) -> dict[str, Any]:
    """Execute ffprobe and return its parsed JSON payload."""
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
        raise MediaProcessError("Не вдалося запустити ffprobe на сервері.") from exc

    try:
        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            process.communicate(),
            timeout=timeout,
        )
    except TimeoutError as exc:
        await _terminate_process(process)
        logger.error("ffprobe timed out after %ds | file=%s", timeout, target)
        raise MediaProcessError(
            "Не вдалося проаналізувати файл: перевищено час очікування."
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
            "Не вдалося прочитати метадані файлу. Можливо, він пошкоджений."
        )

    try:
        return json.loads(stdout_bytes.decode("utf-8", errors="replace"))
    except json.JSONDecodeError as exc:
        logger.error("ffprobe returned invalid JSON for %s: %s", target, exc)
        raise MediaProcessError("Не вдалося розпізнати параметри медіафайлу.") from exc


def _parse_probe_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Extract normalized duration, display width/height, and audio presence from ffprobe JSON."""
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
    if primary_video is not None and abs(_extract_rotation_degrees(primary_video)) % 180 == 90:
        width, height = height, width

    has_audio = any(stream.get("codec_type") == "audio" for stream in streams)

    return {
        "duration": float(duration),
        "width": width,
        "height": height,
        "has_audio": has_audio,
    }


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
            - width (int): Display video width in pixels (0 if no video stream).
            - height (int): Display video height in pixels (0 if no video stream).
            - has_audio (bool): Whether at least one audio stream is present.

    Raises:
        MediaProcessError: If ffprobe fails, times out, or returns invalid JSON.
    """
    payload = await _probe_raw(file_path, timeout=timeout)
    return _parse_probe_payload(payload)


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
        raise MediaProcessError("У цьому відео немає звукової доріжки.")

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
        raise MediaProcessError("Не вдалося створити MP3-файл.")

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
        raise MediaProcessError("У цьому файлі немає відеодоріжки.")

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
        raise MediaProcessError("Не вдалося створити відео-кружечок.")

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


async def _probe_encoded_video(video_path: Path) -> EncodedVideo:
    """Probe a freshly encoded video file for Telegram metadata fields."""
    out_meta = await probe_media(video_path)
    out_duration = float(out_meta["duration"])
    duration_int = max(1, int(round(out_duration))) if out_duration > 0 else 0
    return EncodedVideo(
        path=video_path,
        width=int(out_meta["width"]),
        height=int(out_meta["height"]),
        duration=duration_int,
    )


async def compress_video(
    input_path: Path | str,
    output_path: Path | str,
    preset_key: str,
) -> EncodedVideo:
    """Compress a video using one of the predefined quality presets.

    Preserves aspect ratio, guarantees even dimensions for libx264, and never
    upscales videos smaller than the preset's max side.

    Args:
        input_path: Path to the source video file.
        output_path: Destination path for the compressed .mp4 file.
        preset_key: Preset identifier ("light", "medium", or "strong").

    Returns:
        EncodedVideo with output path, width, height, and duration.

    Raises:
        MediaProcessError: If the preset is unknown, input has no video, or ffmpeg fails.
    """
    preset = COMPRESSION_PRESETS.get(preset_key)
    if preset is None:
        raise MediaProcessError("Невідомий пресет стиснення.")

    src = Path(input_path)
    dst = Path(output_path)

    meta = await probe_media(src)
    if meta["width"] <= 0 or meta["height"] <= 0:
        raise MediaProcessError("У цьому файлі немає відеодоріжки.")

    max_side = preset.max_side
    scale_filter = (
        f"scale='if(gt(iw,ih),max(2,trunc(min({max_side},iw)/2)*2),-2)':"
        f"'if(gt(iw,ih),-2,max(2,trunc(min({max_side},ih)/2)*2))'"
    )

    args: list[str] = [
        "-y",
        "-i", str(src),
        "-vf", scale_filter,
        "-c:v", "libx264",
        "-pix_fmt", "yuv420p",
        "-preset", "fast",
        "-crf", str(preset.crf),
        "-threads", "2",
    ]

    if meta["has_audio"]:
        args.extend(["-c:a", "aac", "-b:a", preset.audio_bitrate])
    else:
        args.append("-an")

    args.extend(["-movflags", "+faststart", str(dst)])

    await run_ffmpeg(args)

    if not dst.exists() or dst.stat().st_size == 0:
        raise MediaProcessError("Не вдалося стиснути відео.")

    return await _probe_encoded_video(dst)


async def convert_video_to_mp4(
    input_path: Path | str,
    output_path: Path | str,
) -> EncodedVideo:
    """Convert a video into universally compatible H.264/AAC MP4."""
    src = Path(input_path)
    dst = Path(output_path)

    meta = await probe_media(src)
    if meta["width"] <= 0 or meta["height"] <= 0:
        raise MediaProcessError("У цьому файлі немає відеодоріжки.")

    args: list[str] = [
        "-y",
        "-i", str(src),
        "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
        "-c:v", "libx264",
        "-preset", "fast",
        "-crf", "23",
        "-pix_fmt", "yuv420p",
        "-threads", "2",
    ]

    if meta["has_audio"]:
        args.extend(["-c:a", "aac", "-b:a", "128k"])
    else:
        args.append("-an")

    args.extend(["-movflags", "+faststart", str(dst)])

    await run_ffmpeg(args)

    if not dst.exists() or dst.stat().st_size == 0:
        raise MediaProcessError("Не вдалося конвертувати відео у MP4.")

    return await _probe_encoded_video(dst)


async def convert_video_to_gif(
    input_path: Path | str,
    output_path: Path | str,
) -> tuple[Path, bool]:
    """Convert a video into an optimized palette GIF (max 15s, 12 fps, <=480px wide).

    Returns:
        Tuple of (output_path, was_trimmed).
    """
    src = Path(input_path)
    dst = Path(output_path)

    meta = await probe_media(src)
    if meta["width"] <= 0 or meta["height"] <= 0:
        raise MediaProcessError("У цьому файлі немає відеодоріжки.")

    raw_duration = float(meta["duration"])
    was_trimmed = raw_duration > GIF_MAX_DURATION

    gif_filter = (
        f"fps={GIF_FPS},"
        f"scale='max(2,trunc(min({GIF_MAX_WIDTH},iw)/2)*2)':-2:flags=lanczos,"
        "split[s0][s1];[s0]palettegen[p];[s1][p]paletteuse"
    )

    args: list[str] = [
        "-y",
        "-i", str(src),
        "-t", str(GIF_MAX_DURATION),
        "-vf", gif_filter,
        "-an",
        "-loop", "0",
        "-threads", "2",
        str(dst),
    ]

    await run_ffmpeg(args)

    if not dst.exists() or dst.stat().st_size == 0:
        raise MediaProcessError("Не вдалося створити GIF.")

    return dst, was_trimmed


async def convert_video_to_webm(
    input_path: Path | str,
    output_path: Path | str,
) -> Path:
    """Convert a video into WebM (VP9 realtime + Opus) tuned for low-resource containers."""
    src = Path(input_path)
    dst = Path(output_path)

    meta = await probe_media(src)
    if meta["width"] <= 0 or meta["height"] <= 0:
        raise MediaProcessError("У цьому файлі немає відеодоріжки.")

    args: list[str] = [
        "-y",
        "-i", str(src),
        "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
        "-c:v", "libvpx-vp9",
        "-deadline", "realtime",
        "-cpu-used", "4",
        "-b:v", "1M",
        "-pix_fmt", "yuv420p",
        "-threads", "2",
    ]

    if meta["has_audio"]:
        args.extend(["-c:a", "libopus", "-b:a", "96k"])
    else:
        args.append("-an")

    args.append(str(dst))

    await run_ffmpeg(args)

    if not dst.exists() or dst.stat().st_size == 0:
        raise MediaProcessError("Не вдалося конвертувати відео у WebM.")

    return dst


async def convert_audio_format(
    input_path: Path | str,
    output_path: Path | str,
    target_format: str,
) -> tuple[Path, int]:
    """Convert an audio file to MP3, Telegram voice OGG (Opus), or WAV.

    Args:
        input_path: Path to the source audio file.
        output_path: Destination path for the converted file.
        target_format: One of "mp3", "ogg", or "wav".

    Returns:
        Tuple of (output_path, duration_int).

    Raises:
        MediaProcessError: If the source has no audio, format is invalid, or ffmpeg fails.
    """
    src = Path(input_path)
    dst = Path(output_path)

    meta = await probe_media(src)
    if not meta["has_audio"]:
        raise MediaProcessError("У цьому файлі немає звукової доріжки.")

    if target_format == "mp3":
        args = [
            "-y",
            "-i", str(src),
            "-vn",
            "-c:a", "libmp3lame",
            "-q:a", "2",
            str(dst),
        ]
    elif target_format == "ogg":
        args = [
            "-y",
            "-i", str(src),
            "-vn",
            "-c:a", "libopus",
            "-b:a", "64k",
            "-vbr", "on",
            str(dst),
        ]
    elif target_format == "wav":
        args = [
            "-y",
            "-i", str(src),
            "-vn",
            "-c:a", "pcm_s16le",
            str(dst),
        ]
    else:
        raise MediaProcessError("Непідтримуваний цільовий формат аудіо.")

    await run_ffmpeg(args)

    if not dst.exists() or dst.stat().st_size == 0:
        raise MediaProcessError(f"Не вдалося конвертувати аудіо у {target_format.upper()}.")

    raw_duration = float(meta["duration"])
    if raw_duration > 0:
        duration_int = max(1, int(round(raw_duration)))
    else:
        duration_int = 0
        try:
            out_meta = await probe_media(dst)
            out_duration = float(out_meta["duration"])
            if out_duration > 0:
                duration_int = max(1, int(round(out_duration)))
        except MediaProcessError:
            logger.warning("Could not re-probe duration for audio output: %s", dst)

    return dst, duration_int


def _load_watermark_font(
    font_size: int,
) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """Load a Cyrillic-capable TrueType font, falling back to Pillow default."""
    for candidate in WATERMARK_FONT_CANDIDATES:
        try:
            return ImageFont.truetype(candidate, size=font_size)
        except OSError:
            continue

    logger.warning(
        "No TrueType font found among %s; falling back to ImageFont.load_default().",
        WATERMARK_FONT_CANDIDATES,
    )
    return ImageFont.load_default()


def _render_watermark_png(text: str, video_width: int, png_path: Path) -> Path:
    """Render a semi-transparent white watermark with dark stroke/shadow to a PNG."""
    font_size = max(18, int(round(video_width * 0.038)))
    font = _load_watermark_font(font_size)
    is_truetype = isinstance(font, ImageFont.FreeTypeFont)

    stroke_width = max(1, font_size // 14) if is_truetype else 0
    shadow_offset = max(2, font_size // 14)

    probe_img = Image.new("RGBA", (1, 1), (0, 0, 0, 0))
    probe_draw = ImageDraw.Draw(probe_img)
    if is_truetype:
        bbox = probe_draw.textbbox((0, 0), text, font=font, stroke_width=stroke_width)
    else:
        bbox = probe_draw.textbbox((0, 0), text, font=font)

    text_w = max(1, int(bbox[2] - bbox[0]))
    text_h = max(1, int(bbox[3] - bbox[1]))
    pad = stroke_width + shadow_offset + 4

    canvas_w = text_w + pad * 2
    canvas_h = text_h + pad * 2
    origin_x = pad - bbox[0]
    origin_y = pad - bbox[1]

    shadow_layer = Image.new("RGBA", (canvas_w, canvas_h), (0, 0, 0, 0))
    shadow_draw = ImageDraw.Draw(shadow_layer)
    if is_truetype:
        shadow_draw.text(
            (origin_x + shadow_offset, origin_y + shadow_offset),
            text,
            font=font,
            fill=(0, 0, 0, 140),
            stroke_width=stroke_width,
            stroke_fill=(0, 0, 0, 140),
        )
    else:
        shadow_draw.text(
            (origin_x + shadow_offset, origin_y + shadow_offset),
            text,
            font=font,
            fill=(0, 0, 0, 160),
        )

    text_layer = Image.new("RGBA", (canvas_w, canvas_h), (0, 0, 0, 0))
    text_draw = ImageDraw.Draw(text_layer)
    if is_truetype:
        text_draw.text(
            (origin_x, origin_y),
            text,
            font=font,
            fill=(255, 255, 255, 191),
            stroke_width=stroke_width,
            stroke_fill=(0, 0, 0, 175),
        )
    else:
        text_draw.text(
            (origin_x, origin_y),
            text,
            font=font,
            fill=(255, 255, 255, 191),
        )

    composed = Image.alpha_composite(shadow_layer, text_layer)

    # Prevent long text from overflowing narrow portrait videos.
    max_png_width = max(32, int(video_width * 0.90))
    if composed.width > max_png_width:
        scale_ratio = max_png_width / composed.width
        resized_w = max(1, int(round(composed.width * scale_ratio)))
        resized_h = max(1, int(round(composed.height * scale_ratio)))
        composed = composed.resize((resized_w, resized_h), Image.Resampling.LANCZOS)

    composed.save(png_path, format="PNG")
    return png_path


async def add_watermark(
    input_path: Path | str,
    output_path: Path | str,
    text: str,
    position: str,
) -> EncodedVideo:
    """Overlay a Pillow-rendered transparent PNG text watermark onto a video.

    Saves watermark.png in the same temporary directory as output_path so that
    cleanup of temp/<uuid>/ removes it automatically.

    Args:
        input_path: Path to the source video file.
        output_path: Destination path for the watermarked .mp4 file.
        text: Watermark text (1..40 characters, Cyrillic/Latin supported).
        position: Position key ("top_left", "top_right", "bottom_left",
            "bottom_right", or "center").

    Returns:
        EncodedVideo with output path, width, height, and duration.
    """
    overlay_expr = WATERMARK_POSITIONS.get(position)
    if overlay_expr is None:
        raise MediaProcessError("Невідома позиція водяного знака.")

    cleaned_text = " ".join(text.split())
    if not (WATERMARK_MIN_LENGTH <= len(cleaned_text) <= WATERMARK_MAX_LENGTH):
        raise MediaProcessError(
            f"Довжина тексту водяного знака має бути від {WATERMARK_MIN_LENGTH} до {WATERMARK_MAX_LENGTH} символів."
        )

    src = Path(input_path)
    dst = Path(output_path)

    payload = await _probe_raw(src)
    meta = _parse_probe_payload(payload)
    if meta["width"] <= 0 or meta["height"] <= 0:
        raise MediaProcessError("У цьому файлі немає відеодоріжки.")

    watermark_png = dst.parent / "watermark.png"
    await asyncio.to_thread(
        _render_watermark_png,
        cleaned_text,
        int(meta["width"]),
        watermark_png,
    )

    streams: list[dict[str, Any]] = payload.get("streams") or []
    audio_codecs = [
        str(stream.get("codec_name") or "").lower()
        for stream in streams
        if stream.get("codec_type") == "audio"
    ]
    can_copy_audio = bool(audio_codecs) and all(
        codec in MP4_COPY_SAFE_AUDIO_CODECS for codec in audio_codecs
    )

    filter_complex = (
        f"[0:v]scale=trunc(iw/2)*2:trunc(ih/2)*2[base];"
        f"[base][1:v]{overlay_expr}[v]"
    )

    def _build_args(audio_mode: str) -> list[str]:
        cmd_args: list[str] = [
            "-y",
            "-i", str(src),
            "-i", str(watermark_png),
            "-filter_complex", filter_complex,
            "-map", "[v]",
        ]
        if audio_mode != "none":
            cmd_args.extend(["-map", "0:a?"])

        cmd_args.extend([
            "-c:v", "libx264",
            "-preset", "fast",
            "-crf", "23",
            "-pix_fmt", "yuv420p",
            "-threads", "2",
        ])

        if audio_mode == "copy":
            cmd_args.extend(["-c:a", "copy"])
        elif audio_mode == "aac":
            cmd_args.extend(["-c:a", "aac", "-b:a", "128k"])
        else:
            cmd_args.append("-an")

        cmd_args.extend(["-movflags", "+faststart", str(dst)])
        return cmd_args

    if not meta["has_audio"]:
        await run_ffmpeg(_build_args("none"))
    elif can_copy_audio:
        try:
            await run_ffmpeg(_build_args("copy"))
        except FFmpegTimeoutError:
            raise
        except MediaProcessError:
            logger.info(
                "Audio stream copy into MP4 failed for %s; retrying with AAC.",
                src,
            )
            await run_ffmpeg(_build_args("aac"))
    else:
        await run_ffmpeg(_build_args("aac"))

    if not dst.exists() or dst.stat().st_size == 0:
        raise MediaProcessError("Не вдалося накласти водяний знак на відео.")

    return await _probe_encoded_video(dst)
