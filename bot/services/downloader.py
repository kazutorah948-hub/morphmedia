"""Asynchronous yt-dlp download service with URL validation and SSRF protection."""

import asyncio
import base64
import binascii
from dataclasses import dataclass
import ipaddress
import json
import logging
import os
from pathlib import Path
import shutil
import socket
import sys
from typing import Literal
from urllib.parse import urlsplit

from bot.config import MAX_UPLOAD_SIZE_BYTES, MAX_UPLOAD_SIZE_MB, YTDLP_COOKIES_B64
from bot.utils.formatting import format_file_size

logger = logging.getLogger(__name__)

DownloadMode = Literal["video", "audio"]

DEFAULT_YTDLP_TIMEOUT: int = 180
DNS_CHECK_TIMEOUT: int = 10
VERSION_CHECK_TIMEOUT: int = 15
MAX_URL_LENGTH: int = 2048
MAX_TITLE_LENGTH: int = 100
LOG_STDERR_LIMIT: int = 1500
LOG_STDOUT_LIMIT: int = 1000

VIDEO_FORMAT_SELECTOR: str = (
    "bv*[vcodec^=avc1][ext=mp4]+ba[ext=m4a]"
    "/b[ext=mp4]"
    "/bv*[height<=720]+ba"
    "/b[height<=720]"
    "/b"
)
AUDIO_FORMAT_SELECTOR: str = "ba/b"

BLOCKED_HOSTNAMES: frozenset[str] = frozenset({
    "localhost",
    "localhost.localdomain",
    "ip6-localhost",
    "ip6-loopback",
})

BLOCKED_HOST_SUFFIXES: tuple[str, ...] = (
    ".localhost",
    ".local",
    ".internal",
)

BLOCKED_IP_NETWORKS = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("::/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)

_IGNORED_EXTENSIONS: frozenset[str] = frozenset({
    ".json",
    ".part",
    ".ytdl",
    ".temp",
    ".txt",
    ".webp",
    ".jpg",
    ".jpeg",
    ".png",
})


class DownloadError(Exception):
    """User-facing error raised when URL download fails."""


class UrlValidationError(DownloadError):
    """Raised when an input URL is invalid or blocked by SSRF rules."""


class DownloadTimeoutError(DownloadError):
    """Raised when yt-dlp exceeds its execution timeout."""


@dataclass(slots=True)
class DownloadedMedia:
    """Metadata for a media file downloaded via yt-dlp."""

    path: Path
    title: str
    file_size: int


def _is_blocked_ip(ip_str: str) -> bool:
    """Return True if the IP address belongs to a local, private, or internal range."""
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False

    candidates = [addr]
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        candidates.append(addr.ipv4_mapped)

    for candidate in candidates:
        if (
            candidate.is_private
            or candidate.is_loopback
            or candidate.is_link_local
            or candidate.is_reserved
            or candidate.is_multicast
            or candidate.is_unspecified
        ):
            return True
        if any(candidate in network for network in BLOCKED_IP_NETWORKS):
            return True

    return False


def validate_url(raw_text: str) -> str:
    """Validate an http/https URL and block local/internal hosts (SSRF protection).

    Args:
        raw_text: Raw message text from the user.

    Returns:
        Normalized URL string if valid and safe.

    Raises:
        UrlValidationError: If the URL is malformed, contains spaces, or points
            to a blocked/internal address.
    """
    url = raw_text.strip()
    if not url:
        raise UrlValidationError("Посилання не може бути порожнім.")

    if len(url) > MAX_URL_LENGTH:
        raise UrlValidationError("Посилання занадто довге.")

    if any(ch.isspace() or ord(ch) < 32 for ch in url):
        raise UrlValidationError(
            "Надішліть одне коректне посилання без пробілів (починається з http:// або https://)."
        )

    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise UrlValidationError(
            "Підтримуються лише посилання http:// або https://."
        )

    hostname = (parsed.hostname or "").lower().rstrip(".")
    if not hostname:
        raise UrlValidationError("Некоректне посилання: не вказано домен сайту.")

    if hostname in BLOCKED_HOSTNAMES or hostname.endswith(BLOCKED_HOST_SUFFIXES):
        raise UrlValidationError(
            "Локальні та внутрішні адреси заблоковані з міркувань безпеки."
        )

    # Try parsing as an IP literal first; if not an IP, require a public-style domain with a dot.
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        if "." not in hostname:
            raise UrlValidationError(
                "Некоректна адреса сайту. Надішліть повне посилання на відео."
            ) from None
    else:
        if _is_blocked_ip(hostname):
            raise UrlValidationError(
                "Локальні та внутрішні IP-адреси заблоковані з міркувань безпеки."
            )

    return url


async def validate_url_dns(url: str) -> None:
    """Resolve the URL hostname and reject domains pointing to internal IPs."""
    hostname = (urlsplit(url).hostname or "").lower().rstrip(".")
    if not hostname:
        raise UrlValidationError("Некоректне посилання.")

    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        pass
    else:
        if _is_blocked_ip(hostname):
            raise UrlValidationError(
                "Локальні та внутрішні IP-адреси заблоковані з міркувань безпеки."
            )
        return

    loop = asyncio.get_running_loop()
    try:
        infos = await asyncio.wait_for(
            loop.getaddrinfo(hostname, None, type=socket.SOCK_STREAM),
            timeout=DNS_CHECK_TIMEOUT,
        )
    except TimeoutError as exc:
        logger.warning("DNS resolution timed out for host=%s", hostname)
        raise DownloadError(
            "Сайт занадто довго не відповідає. Спробуйте пізніше."
        ) from exc
    except socket.gaierror as exc:
        logger.info("DNS resolution failed for host=%s: %s", hostname, exc)
        raise DownloadError(
            "Не вдалося знайти вказаний сайт. Перевірте правильність посилання."
        ) from exc

    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        ip_str = str(sockaddr[0]).split("%", 1)[0]
        if _is_blocked_ip(ip_str):
            logger.warning("Blocked SSRF DNS resolution: host=%s -> ip=%s", hostname, ip_str)
            raise UrlValidationError(
                "Це посилання веде на локальну або внутрішню адресу й заблоковане."
            )


def _write_cookies_file(task_dir: Path) -> Path | None:
    """Decode YTDLP_COOKIES_B64 into an isolated cookies.txt inside task_dir if configured."""
    if not YTDLP_COOKIES_B64:
        return None

    try:
        decoded = base64.b64decode(YTDLP_COOKIES_B64)
    except (binascii.Error, ValueError):
        logger.warning(
            "YTDLP_COOKIES_B64 is not valid base64; continuing download without cookies."
        )
        return None

    if not decoded.strip():
        return None

    cookies_path = task_dir / "cookies.txt"
    cookies_path.write_bytes(decoded)
    try:
        os.chmod(cookies_path, 0o600)
    except OSError:
        logger.debug("Could not chmod cookies file: %s", cookies_path)

    return cookies_path


def _resolve_ytdlp_command() -> list[str]:
    """Return executable prefix for invoking yt-dlp without shell."""
    binary = shutil.which("yt-dlp")
    if binary:
        return [binary]
    return [sys.executable, "-m", "yt_dlp"]


async def _terminate_process(process: asyncio.subprocess.Process) -> None:
    """Forcefully kill a timed-out subprocess and reap it."""
    if process.returncode is not None:
        return
    try:
        process.kill()
    except ProcessLookupError:
        pass
    await process.wait()


def _extract_title(task_dir: Path) -> str:
    """Read and truncate the video/audio title from yt-dlp's .info.json file."""
    for info_file in sorted(task_dir.glob("*.info.json")):
        try:
            payload = json.loads(info_file.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            continue

        raw_title = payload.get("title") or payload.get("fulltitle") or ""
        if not isinstance(raw_title, str):
            continue

        cleaned = " ".join(raw_title.split())
        if not cleaned:
            continue

        if len(cleaned) > MAX_TITLE_LENGTH:
            return cleaned[: MAX_TITLE_LENGTH - 3].rstrip() + "..."
        return cleaned

    return ""


def _find_downloaded_file(task_dir: Path, mode: DownloadMode) -> Path | None:
    """Locate the finished media output file inside task_dir."""
    preferred_ext = ".mp4" if mode == "video" else ".mp3"
    candidates: list[Path] = []

    for item in task_dir.iterdir():
        if not item.is_file():
            continue
        if item.name == "cookies.txt" or item.name.endswith(".info.json"):
            continue
        if item.suffix.lower() in _IGNORED_EXTENSIONS:
            continue
        if item.stat().st_size <= 0:
            continue
        candidates.append(item)

    if not candidates:
        return None

    for candidate in candidates:
        if candidate.suffix.lower() == preferred_ext:
            return candidate

    return max(candidates, key=lambda p: p.stat().st_size)


def _format_oversize_error(mode: DownloadMode, actual_size: int | None = None) -> str:
    """Build a clear Ukrainian message when media exceeds Telegram's 50 MB limit."""
    size_part = f" ({format_file_size(actual_size)})" if actual_size else ""
    if mode == "video":
        return (
            f"Файл занадто великий{size_part} і перевищує ліміт Telegram ({MAX_UPLOAD_SIZE_MB} МБ).\n"
            "Спробуйте завантажити лише аудіо (🎵 Аудіо (MP3))."
        )
    return (
        f"Аудіофайл занадто великий{size_part} і перевищує ліміт Telegram ({MAX_UPLOAD_SIZE_MB} МБ)."
    )


def _translate_ytdlp_error(raw_output: str, mode: DownloadMode) -> str:
    """Convert raw yt-dlp stderr/stdout into a concise Ukrainian user message."""
    lowered = raw_output.lower()

    if any(
        token in lowered
        for token in (
            "sign in to confirm",
            "confirm you're not a bot",
            "confirm you’re not a bot",
            "not a bot",
            "login required",
            "sign in to view",
            "use --cookies",
            "authentication",
            "age-restricted",
            "members-only",
            "too many requests",
            "http error 429",
            "captcha",
        )
    ):
        return (
            "Сайт вимагає авторизацію або перевірку на бота. "
            "Спробуйте інше посилання або повторіть пізніше."
        )

    if any(
        token in lowered
        for token in (
            "requested format is not available",
            "only images are available",
        )
    ):
        return (
            "Не вдалося отримати відео або аудіо для цього посилання "
            "(сайт не віддав доступні формати). Спробуйте інше відео або повторіть пізніше."
        )

    if any(
        token in lowered
        for token in (
            "file is larger than max-filesize",
            "larger than max-filesize",
            "max-filesize",
        )
    ):
        return _format_oversize_error(mode)

    if any(
        token in lowered
        for token in (
            "unsupported url",
            "drm",
            "widevine",
            "fairplay",
            "protected by",
            "no video formats found",
        )
    ):
        return "Цей сайт не підтримується або контент захищений DRM."

    if any(
        token in lowered
        for token in (
            "video unavailable",
            "private video",
            "this video is private",
            "has been removed",
            "been deleted",
            "not available",
            "unavailable",
            "blocked in your country",
            "geo",
            "copyright",
            "account terminated",
            "http error 404",
            "404 not found",
            "unable to download webpage",
        )
    ):
        return "Відео недоступне, видалене або є приватним."

    return "Не вдалося завантажити медіа за цим посиланням. Перевірте його або спробуйте інше."


async def _probe_command_version(cmd: list[str]) -> str | None:
    """Run a version command asynchronously and return its first output line."""
    try:
        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError:
        return None

    try:
        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            process.communicate(),
            timeout=VERSION_CHECK_TIMEOUT,
        )
    except TimeoutError:
        await _terminate_process(process)
        return "timeout"

    output = (stdout_bytes or stderr_bytes).decode("utf-8", errors="replace").strip()
    if process.returncode != 0 or not output:
        return None
    return output.splitlines()[0].strip()


def _resolve_deno_binary() -> str | None:
    """Locate deno executable on PATH or via the deno PyPI package helper."""
    on_path = shutil.which("deno")
    if on_path:
        return on_path
    try:
        from deno import find_deno_exe  # type: ignore[import-not-found]
    except Exception:
        return None
    try:
        exe = find_deno_exe()
    except Exception:
        return None
    return str(exe) if exe else None


async def log_downloader_diagnostics() -> None:
    """Log yt-dlp version, deno runtime version, and cookies byte size once at startup."""
    ytdlp_version = await _probe_command_version([*_resolve_ytdlp_command(), "--version"])
    if ytdlp_version is None:
        ytdlp_version = "not found"

    deno_bin = _resolve_deno_binary()
    deno_version = (
        await _probe_command_version([deno_bin, "--version"])
        if deno_bin is not None
        else None
    )
    if deno_version is None:
        deno_version = "not found"

    if not YTDLP_COOKIES_B64:
        cookies_status = "0 bytes (not configured)"
    else:
        try:
            decoded_cookies = base64.b64decode(YTDLP_COOKIES_B64)
            cookies_status = f"{len(decoded_cookies)} bytes"
        except (binascii.Error, ValueError):
            cookies_status = "invalid base64"

    logger.info(
        "Downloader diagnostics | yt-dlp=%s | deno=%s | cookies=%s",
        ytdlp_version,
        deno_version,
        cookies_status,
    )
    if deno_version == "not found":
        logger.warning(
            "Deno JS runtime was not found; YouTube downloads may lack formats."
        )


async def download_media(
    url: str,
    task_dir: Path,
    mode: DownloadMode,
    timeout: int = DEFAULT_YTDLP_TIMEOUT,
) -> DownloadedMedia:
    """Download video (MP4) or audio (MP3) from a URL into task_dir via yt-dlp.

    Args:
        url: Validated http/https URL.
        task_dir: Isolated temporary directory (temp/<uuid>/) for this task.
        mode: Either "video" (MP4) or "audio" (MP3).
        timeout: Maximum yt-dlp execution time in seconds (default 180).

    Returns:
        DownloadedMedia with local file path, truncated title, and byte size.

    Raises:
        DownloadError: On validation failure, timeout, oversize file, or yt-dlp error.
    """
    clean_url = validate_url(url)
    await validate_url_dns(clean_url)

    # Always write a fresh per-task cookies copy in temp/<uuid>/cookies.txt.
    cookies_path = _write_cookies_file(task_dir)

    cmd: list[str] = [
        *_resolve_ytdlp_command(),
        "--no-playlist",
        "--no-progress",
        "--restrict-filenames",
        "--write-info-json",
        "--max-filesize", f"{MAX_UPLOAD_SIZE_MB}M",
        "-o", str(task_dir / "media.%(ext)s"),
    ]

    if cookies_path is not None:
        cmd.extend(["--cookies", str(cookies_path)])

    if mode == "video":
        cmd.extend([
            "-f", VIDEO_FORMAT_SELECTOR,
            "--merge-output-format", "mp4",
        ])
    elif mode == "audio":
        cmd.extend([
            "-f", AUDIO_FORMAT_SELECTOR,
            "-x",
            "--audio-format", "mp3",
            "--audio-quality", "2",
        ])
    else:
        raise DownloadError("Невідомий режим завантаження.")

    # Pass "--" so the URL can never be interpreted as a yt-dlp CLI flag.
    cmd.extend(["--", clean_url])

    try:
        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        logger.error("yt-dlp binary not found: %s", exc)
        raise DownloadError("Не вдалося запустити yt-dlp на сервері.") from exc

    try:
        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            process.communicate(),
            timeout=timeout,
        )
    except TimeoutError as exc:
        await _terminate_process(process)
        logger.error("yt-dlp timed out after %ds | mode=%s | url=%s", timeout, mode, clean_url)
        raise DownloadTimeoutError(
            "Завантаження тривало занадто довго. Спробуйте коротше відео або інше посилання."
        ) from exc

    stdout_text = stdout_bytes.decode("utf-8", errors="replace").strip()
    stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()
    combined_output = f"{stderr_text}\n{stdout_text}".strip()

    if process.returncode != 0:
        logger.error(
            "yt-dlp failed with code %s | mode=%s | url=%s | stderr=%s | stdout=%s",
            process.returncode,
            mode,
            clean_url,
            stderr_text[:LOG_STDERR_LIMIT],
            stdout_text[-LOG_STDOUT_LIMIT:],
        )
        raise DownloadError(_translate_ytdlp_error(combined_output, mode))

    output_path = _find_downloaded_file(task_dir, mode)
    if output_path is None:
        logger.error(
            "yt-dlp exited 0 without producing media file | mode=%s | url=%s | stderr=%s | stdout=%s",
            mode,
            clean_url,
            stderr_text[:LOG_STDERR_LIMIT],
            stdout_text[-LOG_STDOUT_LIMIT:],
        )
        if "max-filesize" in combined_output.lower() or "larger than" in combined_output.lower():
            raise DownloadError(_format_oversize_error(mode))
        raise DownloadError(_translate_ytdlp_error(combined_output, mode))

    actual_size = output_path.stat().st_size
    if actual_size >= MAX_UPLOAD_SIZE_BYTES:
        logger.info(
            "Downloaded file exceeds upload limit (%d bytes) | mode=%s | url=%s",
            actual_size,
            mode,
            clean_url,
        )
        raise DownloadError(_format_oversize_error(mode, actual_size=actual_size))

    title = _extract_title(task_dir)
    return DownloadedMedia(
        path=output_path,
        title=title,
        file_size=actual_size,
    )
