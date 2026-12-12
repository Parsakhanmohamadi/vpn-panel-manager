from dataclasses import dataclass
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from app.handlers.panel_ui import answer_callback, render
from app.keyboards.panels import PanelAction, action, menu
from app.services.group_reports import GroupReports
from app.services.monitoring_settings import MonitoringSettings


class MonitorSettingsState(StatesGroup):
    number = State()


@dataclass(frozen=True)
class PendingNumber:
    field: str
    screen: int


async def show_monitoring_settings(
    message: Message, settings: MonitoringSettings, timezone: ZoneInfo, *, screen: int | None = None,
) -> None:
    options = await settings.get()
    status = "فعال" if options.notifications_enabled else "غیرفعال"
    toggle = "غیرفعال‌کردن هشدارها" if options.notifications_enabled else "فعال‌کردن هشدارها"
    await render(
        message,
        f"⚙️ تنظیمات پایش\n\n"
        f"فاصلهٔ بررسی: {options.interval} ثانیه\n"
        f"تعداد خطاهای متوالی برای هشدار: {options.failure_threshold}\n"
        f"هشدار تغییر وضعیت: {status}\n"
        f"منطقهٔ زمانی نمایش: {timezone.key}\nمبنای مصرف و تعرفه: GB مطابق پنل (۱۰۲۴³ بایت)",
        menu(
            [action(toggle, "monitor_notifications", int(not options.notifications_enabled))],
            [action("تغییر فاصلهٔ بررسی", "monitor_interval")],
            [action("تغییر تعداد خطاهای متوالی", "monitor_threshold")],
            [action("↩️ منوی اصلی", "home")],
        ),
        screen=screen if screen is not None else message.message_id,
    )


def make_monitoring_settings_router(*, timezone: ZoneInfo) -> Router:
    router = Router(name="monitoring-settings")

    @router.callback_query(PanelAction.filter(
        F.action.in_({"monitor_notifications", "monitor_interval", "monitor_threshold"})
    ))
    async def setting_action(
        callback: CallbackQuery, callback_data: PanelAction, state: FSMContext,
        monitoring_settings: MonitoringSettings, group_reports: GroupReports,
    ) -> None:
        message = await answer_callback(callback)
        await state.clear()
        if callback_data.action == "monitor_notifications":
            await monitoring_settings.update(notifications_enabled=bool(callback_data.item))
            setting = "روشن" if callback_data.item else "خاموش"
            await group_reports.audit(callback.from_user.id, f"هشدارهای پایش را {setting} کرد")
            await show_monitoring_settings(message, monitoring_settings, timezone)
            return
        interval = callback_data.action == "monitor_interval"
        text = "فاصلهٔ بررسی را بر حسب ثانیه وارد کنید." if interval else "تعداد خطاهای متوالی را وارد کنید."
        screen = await render(message, text, menu([action("↩️ تنظیمات", "settings")]), screen=message.message_id)
        await state.set_state(MonitorSettingsState.number)
        await state.set_data({"monitor_number": PendingNumber("interval" if interval else "failure_threshold", screen)})

    @router.message(MonitorSettingsState.number)
    async def receive_number(
        message: Message, state: FSMContext, monitoring_settings: MonitoringSettings, group_reports: GroupReports,
    ) -> None:
        pending = (await state.get_data()).get("monitor_number")
        if not isinstance(pending, PendingNumber):
            return
        digits = (message.text or "").strip().translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
        if not digits.isascii() or not digits.isdecimal() or len(digits) > 19 or not 1 <= int(digits) < 2**63:
            screen = await render(
                message, "لطفاً یک عدد صحیح مثبت وارد کنید.", menu([action("↩️ تنظیمات", "settings")]),
                screen=pending.screen,
            )
            await state.update_data(monitor_number=PendingNumber(pending.field, screen))
            return
        await monitoring_settings.update(**{pending.field: int(digits)})
        field = "فاصلهٔ بررسی" if pending.field == "interval" else "آستانهٔ خطای پایش"
        await group_reports.audit(message.from_user.id, f"{field} را به {int(digits)} تغییر داد")
        await state.clear()
        await show_monitoring_settings(message, monitoring_settings, timezone, screen=pending.screen)

    return router
