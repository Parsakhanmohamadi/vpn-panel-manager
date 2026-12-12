from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup


class PanelAction(CallbackData, prefix="pn"):
    action: str
    item: int = 0


class GroupAction(CallbackData, prefix="grp"):
    action: str
    chat_id: int = 0


def group_button(text: str, action: str, chat_id: int = 0) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=GroupAction(action=action, chat_id=chat_id).pack())


class FormAction(CallbackData, prefix="pf"):
    nonce: str
    action: str
    value: str = ""


def action(text: str, name: str, item: int = 0) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=PanelAction(action=name, item=item).pack())


def menu(*rows: list[InlineKeyboardButton]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=list(rows))


def main_menu() -> InlineKeyboardMarkup:
    return menu(
        [action("➕ افزودن پنل", "add"), action("🖥 مدیریت پنل‌ها", "list")],
        [action("📊 حجم مصرفی", "traffic"), action("💰 محاسبه هزینه مصرف", "cost")],
        [action("📈 آمار کلی", "stats"), action("⚙️ تنظیمات", "settings")],
        [action("مدیریت تگ‌ها", "tags"), group_button("اتصال به گروه تلگرامی", "open")],
        [action("محاسبه اتوماتیک", "automatic")],
    )
