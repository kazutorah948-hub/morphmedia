"""Bot update routers."""

from aiogram import Router

from bot.handlers import download, media, start


def create_root_router() -> Router:
    """Assemble and return the root router with all handler modules attached.

    Router order matters:
    1. start: /start and /help always work in any FSM state.
    2. download: text messages containing an http(s):// URL override active FSM (e.g. watermark).
    3. media: file/video uploads (even with captions) and catch-all callback stay handled here.
    """
    root_router = Router(name="root")
    root_router.include_router(start.router)
    root_router.include_router(download.router)
    root_router.include_router(media.router)
    return root_router
