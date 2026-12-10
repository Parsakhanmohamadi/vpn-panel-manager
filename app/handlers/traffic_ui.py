from collections.abc import Callable

from aiogram.types import InlineKeyboardButton, Message

from app.config import TrafficUnitMode
from app.handlers.panel_form import panel_label
from app.handlers.panel_ui import render
from app.keyboards.panels import action, menu
from app.panels.base import AdminScope
from app.services.panel_manager import PanelManager
from app.services.traffic_service import TrafficScale, unit_label

_SOURCE_PAGE_SIZE = 6
_PANEL_PAGE_SIZE = 8

ADMIN_SCOPE_TEXT = {
    AdminScope.ALL: "دامنهٔ دسترسی: همهٔ ادمین‌های پنل",
    AdminScope.VISIBLE: "دامنهٔ دسترسی محدود است. فقط ادمین‌های قابل مشاهده در فهرست آمده‌اند.",
    AdminScope.CURRENT_ONLY: "مجوز فهرست ادمین‌ها در دسترس نیست. فقط حساب جاری قابل بررسی است.",
}

TrafficButton = Callable[[str, str, int], InlineKeyboardButton]


def source_label(label: str) -> str:
    text = " ".join(label.splitlines())
    return text if len(text) <= 120 else f"{text[:119]}…"


def page_buttons(button: TrafficButton, operation: str, page: int, total: int) -> list[InlineKeyboardButton]:
    buttons = []
    if page:
        buttons.append(button("◀️ قبلی", operation, page - 1))
    if (page + 1) * _SOURCE_PAGE_SIZE < total:
        buttons.append(button("بعدی ▶️", operation, page + 1))
    return buttons


def source_page_index(page: int, count: int) -> int:
    return max(0, min(page, (count - 1) // _SOURCE_PAGE_SIZE))


def source_page_slice(page: int) -> slice:
    start = page * _SOURCE_PAGE_SIZE
    return slice(start, start + _SOURCE_PAGE_SIZE)


def unit_buttons(button: TrafficButton, mode: TrafficUnitMode) -> list[InlineKeyboardButton]:
    return [button("خودکار", "unit", 0)] + [
        button(unit_label(mode, scale), "unit", number) for number, scale in enumerate(TrafficScale, start=1)
    ]


async def show_traffic_panels(message: Message, manager: PanelManager, page: int, *, for_cost: bool = False) -> None:
    panels, total, page = await manager.page(page, _PANEL_PAGE_SIZE)
    operation = "cost" if for_cost else "traffic"
    rows = [
        [action(f"{panel.name} | {panel_label(panel.panel_type, panel.panel_version)}", operation, panel.id)]
        for panel in panels
    ]
    navigation = []
    if page:
        navigation.append(action("◀️ قبلی", f"{operation}_page", page - 1))
    if (page + 1) * _PANEL_PAGE_SIZE < total:
        navigation.append(action("بعدی ▶️", f"{operation}_page", page + 1))
    if navigation:
        rows.append(navigation)
    rows.append([action("↩️ منوی اصلی", "home")])
    text = "یک پنل را برای محاسبهٔ هزینه انتخاب کنید." if for_cost else "📊 یک پنل را برای گزارش مصرف انتخاب کنید."
    await render(message, text if panels else "پنلی ثبت نشده است.", menu(*rows), screen=message.message_id)


async def show_traffic_modes(message: Message, *, for_cost: bool = False) -> None:
    title = "💰 محاسبهٔ هزینهٔ مصرف" if for_cost else "📊 حجم مصرفی"
    prefix = "محاسبه هزینهٔ" if for_cost else "دریافت مصرف"
    operation = "cost" if for_cost else "traffic"
    await render(
        message, title,
        menu(
            [action(f"{prefix} یک پنل", f"{operation}_page")],
            [action(f"{prefix} چند پنل", f"{operation}_multi")],
            [action(f"{prefix} تمام پنل‌ها", f"{operation}_all")],
            [action("↩️ منوی اصلی", "home")],
        ),
        screen=message.message_id,
    )
