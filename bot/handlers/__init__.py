"""Bot update routers."""

from aiogram import Router

from bot.handlers import download, media, start


def create_root_router() -> Router:
    """Assemble and return the root router with all handler modules attached.

    Router order matters:
    1. start: /start and /help always work in any FSM state.
    2. download: direct http(s):// messages override other FSM states (e.g. watermark).
    3. media: file uploads override DownloadStates, and catch-all callback closes stale buttons.
    """
    root_router = Router(name="root")
    root_router.include_router(start.router)
    root_router.include_router(download.router)
    root_router.include_router(media.router)
    return root_router
