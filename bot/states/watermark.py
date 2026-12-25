"""FSM states for the video watermark workflow."""

from aiogram.fsm.state import State, StatesGroup


class WatermarkStates(StatesGroup):
    """Conversation states used when collecting watermark text and position."""

    waiting_for_text = State()
    waiting_for_position = State()
