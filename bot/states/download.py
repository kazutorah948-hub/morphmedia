"""FSM states for the download-by-URL workflow."""

from aiogram.fsm.state import State, StatesGroup


class DownloadStates(StatesGroup):
    """Conversation states used when waiting for a media URL from the user."""

    waiting_for_url = State()
