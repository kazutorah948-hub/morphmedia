"""FSM states for the upcoming watermark workflow."""

from aiogram.fsm.state import State, StatesGroup


class WatermarkStates(StatesGroup):
    """Conversation states used when collecting watermark parameters."""

    waiting_for_text = State()
