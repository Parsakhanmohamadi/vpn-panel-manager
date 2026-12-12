from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup


class ChecklistAction(CallbackData, prefix="pcheck"):
    entry: int


def checklist_button(entry_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text="✅ پرداخت شد", callback_data=ChecklistAction(entry=entry_id).pack(),
    )]])
