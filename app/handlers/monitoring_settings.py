from dataclasses import dataclass
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from app.handlers.panel_ui import answer_callback, render
from app.keyboards.panels import PanelAction, action, menu
from app.services.group_reports import GroupReports
from app.services.report_layout import report_section
from app.services.monitoring_settings import MonitoringSettings


NUMBER_SETTINGS = {
    "monitor_interval": ("interval", "فاصلهٔ بررسی بر حسب ثانیه", 2**63 - 1),
    "monitor_threshold": ("failure_threshold", "تعداد خطاهای متوالی", 2**63 - 1),
    "hourly_interval": ("hourly_report_hours", "فاصلهٔ گزارش ساعتی بر حسب ساعت", 24),
}
SETTING_ACTIONS = {*NUMBER_SETTINGS, "monitor_notifications"}


class MonitorSettingsState(StatesGroup):
    number = State()


@dataclass(frozen=True)
class PendingNumber:
    action: str
    screen: int


async def show_monitoring_settings(
    message: Message, settings: MonitoringSettings, timezone: ZoneInfo, *, screen: int | None = None,
) -> None:
    options = await settings.get()
    status = "فعال" if options.notifications_enabled else "غیرفعال"
    toggle = "غیرفعال‌کردن هشدارها" if options.notifications_enabled else "فعال‌کردن هشدارها"
    await render(
        message,
        f"⚙️ تنظیمات پایش\n\n{report_section('اتصال پنل‌ها')}\n"
        f"فاصلهٔ بررسی: {options.interval} ثانیه\n"
        f"تعداد خطاهای متوالی برای هشدار: {options.failure_threshold}\n"
        f"هشدار تغییر وضعیت: {status}\n\n{report_section('گزارش‌ها')}\n"
        f"فاصلهٔ گزارش ساعتی گروه: {options.hourly_report_hours} ساعت\n"
        f"منطقهٔ زمانی نمایش: {timezone.key}\nمبنای مصرف و تعرفه: GB مطابق پنل (۱۰۲۴³ بایت)",
        menu(
            [action(toggle, "monitor_notifications", int(not options.notifications_enabled))],
            [action("تغییر فاصلهٔ بررسی", "monitor_interval")],
            [action("تغییر تعداد خطاهای متوالی", "monitor_threshold")],
            [action("تغییر فاصلهٔ گزارش ساعتی", "hourly_interval")],
            [action("↩️ منوی اصلی", "home")],
        ),
        screen=screen if screen is not None else message.message_id,
    )


def make_monitoring_settings_router(*, timezone: ZoneInfo) -> Router:
    router = Router(name="monitoring-settings")

    @router.callback_query(PanelAction.filter(
        F.action.in_(SETTING_ACTIONS)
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
        _, label, upper = NUMBER_SETTINGS[callback_data.action]
        range_text = " (۱ تا ۲۴)" if upper == 24 else ""
        text = f"{label} را وارد کنید{range_text}."
        screen = await render(message, text, menu([action("↩️ تنظیمات", "settings")]), screen=message.message_id)
        await state.set_state(MonitorSettingsState.number)
        await state.set_data({"monitor_number": PendingNumber(callback_data.action, screen)})

    @router.message(MonitorSettingsState.number)
    async def receive_number(
        message: Message, state: FSMContext, monitoring_settings: MonitoringSettings, group_reports: GroupReports,
    ) -> None:
        pending = (await state.get_data()).get("monitor_number")
        if not isinstance(pending, PendingNumber):
            return
        digits = (message.text or "").strip().translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
        field, label, upper = NUMBER_SETTINGS[pending.action]
        if not digits.isascii() or not digits.isdecimal() or len(digits) > 19 or not 1 <= int(digits) <= upper:
            error = "لطفاً یک عدد صحیح بین ۱ و ۲۴ وارد کنید." if upper == 24 else "لطفاً یک عدد صحیح مثبت وارد کنید."
            screen = await render(
                message, error, menu([action("↩️ تنظیمات", "settings")]),
                screen=pending.screen,
            )
            await state.update_data(monitor_number=PendingNumber(pending.action, screen))
            return
        await monitoring_settings.update(**{field: int(digits)})
        await group_reports.audit(message.from_user.id, f"{label} را به {int(digits)} تغییر داد")
        await state.clear()
        await show_monitoring_settings(message, monitoring_settings, timezone, screen=pending.screen)

    return router
