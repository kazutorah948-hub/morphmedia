"""Bot update routers."""

from aiogram import Router

from bot.handlers import media, start


def create_root_router() -> Router:
    """Assemble and return the root router with all handler modules attached."""
    root_router = Router(name="root")
    root_router.include_router(start.router)
    root_router.include_router(media.router)
    return root_router
