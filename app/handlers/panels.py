import secrets
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.filters import Command, ExceptionTypeFilter
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, ErrorEvent, InlineKeyboardButton, Message
from sqlalchemy.exc import SQLAlchemyError

from app.handlers.automatic_accounting import make_automatic_router, show_automatic
from app.handlers.admin_tags import make_admin_tag_router, start_admin_tags
from app.handlers.admin_traffic import make_admin_traffic_router, start_admin_report
from app.handlers.group_reports import make_group_router
from app.handlers.monitoring_settings import SETTING_ACTIONS, make_monitoring_settings_router, show_monitoring_settings
from app.handlers.multi_panel_traffic import make_multi_panel_router, start_multi_panel_report, start_tag_cost
from app.handlers.outbound_traffic import make_outbound_router, start_outbound_report
from app.handlers.panel_form import PanelForm, make_form_router, panel_label, show_step, start_manual_code
from app.handlers.panel_tags import make_tags_router, prompt_for_tag, show_tags
from app.handlers.panel_ui import answer_callback, render, time_text
from app.handlers.pricing import make_pricing_router, start_tariff_settings
from app.handlers.traffic_ui import show_traffic_modes, show_traffic_panels
from app.keyboards.panels import PanelAction, action, main_menu, menu
from app.panels.base import PanelHealth
from app.services.automatic_accounting import AutomaticAccounting
from app.services.group_reports import GroupReports
from app.services.monitoring_settings import MonitoringSettings
from app.services.panel_manager import STATUS_TEXT, PanelChanged, PanelManager
from app.services.panel_tags import PanelTags
from app.services.report_layout import report_label, report_section
from app.services.security import CredentialProtectionError

_PAGE_SIZE = 4


class RemovePanel(CallbackData, prefix="rm"):
    nonce: str


def _panel_buttons(panel_id: int) -> list[list[InlineKeyboardButton]]:
    return [
        [action("📊 مصرف", "traffic", panel_id), action("💰 هزینه", "cost", panel_id),
         action("🔄 تست اتصال", "check", panel_id)],
        [action("✏️ ویرایش", "edit", panel_id), action("🏷 تعرفه‌ها", "tariffs", panel_id),
         action("🗑 حذف", "remove", panel_id)],
    ]


async def _show_list(message: Message, manager: PanelManager, page: int, timezone: ZoneInfo, *, notice="") -> None:
    panels, total, page = await manager.page(page, _PAGE_SIZE)
    rows = []
    summary = [f"🖥 مدیریت پنل‌ها ({total})"]
    if notice:
        summary.append(notice)
    if not panels:
        summary.append("پنلی ثبت نشده است.")
    for panel in panels:
        summary.append(
            f"{report_section(report_label(panel.name))}\n"
            f"{panel_label(panel.panel_type, panel.panel_version)}\n"
            f"{STATUS_TEXT[PanelHealth(panel.status)]}\n"
            f"آخرین بررسی: {time_text(panel.last_checked_at, timezone)}\n"
            f"آخرین اتصال موفق: {time_text(panel.last_online_at, timezone)}"
        )
        rows.append([action(f"📋 {panel.name}", "detail", panel.id)])
        rows.extend(_panel_buttons(panel.id))
    nav = []
    if page > 0:
        nav.append(action("◀️ قبلی", "list", page - 1))
    if (page + 1) * _PAGE_SIZE < total:
        nav.append(action("بعدی ▶️", "list", page + 1))
    if nav:
        rows.append(nav)
    rows.extend([[action("🔄 به‌روزرسانی وضعیت همه", "refresh")], [action("↩️ منوی اصلی", "home")]])
    await render(message, "\n\n".join(summary), menu(*rows), screen=message.message_id)


async def _show_detail(message: Message, manager: PanelManager, panel_id: int, timezone: ZoneInfo, *, notice="") -> None:
    panel, prices = await manager.panel(panel_id)
    tag = await PanelTags(manager.sessions).get(panel.tag_id) if panel.panel_type == "sanaei" and panel.tag_id is not None else None
    text = (
        f"📋 {report_label(panel.name)}\n"
        f"{panel_label(panel.panel_type, panel.panel_version)}\n"
        f"{STATUS_TEXT[PanelHealth(panel.status)]}\n"
        f"آخرین بررسی: {time_text(panel.last_checked_at, timezone)}\n"
        f"آخرین اتصال موفق: {time_text(panel.last_online_at, timezone)}\n"
        f"آدرس: {panel.base_url}\n"
        + (f"تگ: {report_label(tag.name) if tag else 'بدون تگ'}\n" if panel.panel_type == "sanaei" else "")
        + f"\n{report_section('تعرفه‌ها')}\n"
        + "\n".join(f"تعرفه {number}: {price:,} تومان" if price else f"تعرفه {number}: غیرفعال"
                    for number, price in enumerate(prices, start=1))
    )
    if notice:
        text += f"\n\n{notice}"
    buttons = _panel_buttons(panel_id)
    if panel.panel_type == "pasarguard":
        buttons.append([action("تگ ادمین‌ها", "admin_tags", panel_id)])
    await render(message, text, menu(*buttons, [action("↩️ مدیریت پنل‌ها", "list")]),
                 screen=message.message_id)


def make_panel_router(*, timezone: ZoneInfo) -> Router:
    router = Router(name="panel-management")

    @router.message(Command("cancel"))
    async def cancel(message: Message, state: FSMContext) -> None:
        await state.clear()
        await render(message, "عملیات لغو شد.", main_menu())

    @router.callback_query(RemovePanel.filter())
    async def confirm_removal(
        callback: CallbackQuery, callback_data: RemovePanel, state: FSMContext, panel_manager: PanelManager,
        group_reports: GroupReports,
    ) -> None:
        data = await state.get_data()
        pending = data.get("pending_removal")
        if pending is None or callback_data.nonce != pending[0] or callback.message.message_id != pending[1]:
            await callback.answer("این تأیید دیگر معتبر نیست.", show_alert=True)
            return
        message = await answer_callback(callback)
        await panel_manager.delete(pending[2])
        await group_reports.audit(callback.from_user.id, "پنل را حذف کرد", pending[2].id)
        await state.clear()
        await _show_list(message, panel_manager, 0, timezone, notice="پنل از فهرست محلی ربات حذف شد.")

    @router.callback_query(PanelAction.filter(~F.action.in_(SETTING_ACTIONS)))
    async def panel_action(
        callback: CallbackQuery, callback_data: PanelAction, state: FSMContext, panel_manager: PanelManager,
        monitoring_settings: MonitoringSettings, automatic_accounting: AutomaticAccounting,
    ) -> None:
        message = await answer_callback(callback)
        operation, item = callback_data.action, callback_data.item
        await state.clear()
        match operation:
            case "home":
                await render(message, "منوی اصلی", main_menu(), screen=message.message_id)
            case "list":
                await _show_list(message, panel_manager, item, timezone)
            case "add":
                await show_step(message, state, PanelForm(message.message_id))
            case "detail":
                await _show_detail(message, panel_manager, item, timezone)
            case "edit":
                original = await panel_manager.edit_snapshot(item)
                await show_step(message, state, PanelForm.from_edit(message.message_id, original))
            case "remove":
                panel, _ = await panel_manager.panel(item)
                nonce = secrets.token_hex(5)
                screen = await render(
                    message, f"پنل «{panel.name}» از فهرست ربات حذف شود؟",
                    menu(
                        [InlineKeyboardButton(text="🗑 تأیید حذف", callback_data=RemovePanel(nonce=nonce).pack())],
                        [action("✖️ لغو", "detail", item)],
                    ),
                    screen=message.message_id,
                )
                await state.set_data({"pending_removal": (nonce, screen, panel)})
            case "check":
                result = await panel_manager.check_saved(item)
                if result.needs_2fa:
                    await start_manual_code(message, state, item, result)
                else:
                    await _show_detail(message, panel_manager, item, timezone,
                                       notice=f"نتیجهٔ تست: {STATUS_TEXT[result.status]}\n{result.error or ''}")
            case "refresh":
                await render(message, "در حال بررسی اتصال پنل‌ها…", screen=message.message_id)
                counts = await panel_manager.refresh_all()
                notice = "\n".join(f"{STATUS_TEXT[status]}: {count}" for status, count in counts.items())
                await _show_list(message, panel_manager, 0, timezone, notice=notice)
            case "stats":
                counts = await panel_manager.status_counts()
                lines = [f"پنل‌های ثبت‌شده: {sum(counts.values())}"]
                lines.extend(f"{STATUS_TEXT[status]}: {counts[status]}" for status in PanelHealth)
                await render(message, "📈 آمار کلی\n\n" + "\n".join(lines),
                             menu([action("↩️ منوی اصلی", "home")]), screen=message.message_id)
            case "traffic" | "cost" if item:
                panel, _ = await panel_manager.panel(item)
                if panel.panel_type == "pasarguard":
                    await start_admin_report(message, state, panel, panel_manager, for_cost=operation == "cost")
                else:
                    await start_outbound_report(
                        message, state, panel, panel_manager, timezone, for_cost=operation == "cost",
                    )
            case "traffic" | "cost":
                await show_traffic_modes(message, for_cost=operation == "cost")
            case "traffic_page" | "cost_page":
                await show_traffic_panels(message, panel_manager, item, for_cost=operation == "cost_page")
            case "traffic_multi" | "traffic_all" | "cost_multi" | "cost_all":
                await start_multi_panel_report(
                    message, state, panel_manager, all_panels=operation.endswith("_all"),
                    for_cost=operation.startswith("cost_"),
                )
            case "tags" | "cost_tags":
                await show_tags(message, panel_manager, item, for_cost=operation == "cost_tags")
            case "tag_add":
                await prompt_for_tag(message, state)
            case "admin_tags":
                await start_admin_tags(message, state, panel_manager, item)
            case "cost_tag":
                await start_tag_cost(message, state, panel_manager, item)
            case "tariffs":
                await start_tariff_settings(message, state, panel_manager, item)
            case "automatic":
                await show_automatic(message, state, automatic_accounting)
            case "settings":
                await show_monitoring_settings(message, monitoring_settings, timezone)

    @router.error(ExceptionTypeFilter(PanelChanged, CredentialProtectionError, SQLAlchemyError))
    async def management_error(event: ErrorEvent, state: FSMContext, group_reports: GroupReports) -> None:
        if not isinstance(event.exception, PanelChanged):
            await group_reports.error("دسترسی به داده‌های محلی پنل ممکن نشد.")
        await state.clear()
        if event.update.callback_query:
            message = event.update.callback_query.message
            screen = message.message_id if isinstance(message, Message) else None
        else:
            message = event.update.message
            screen = None
        if isinstance(message, Message):
            text = ("پنل حذف شده یا تنظیمات آن تغییر کرده است. دوباره از فهرست انتخاب کنید."
                    if isinstance(event.exception, PanelChanged) else "دسترسی به داده‌های محلی پنل ممکن نشد.")
            await render(message, text, menu([action("↩️ مدیریت پنل‌ها", "list")]), screen=screen)

    @router.error()
    async def unhandled_update(event: ErrorEvent, group_reports: GroupReports) -> None:
        await group_reports.error("پردازش یک درخواست در ربات ناموفق بود.")
        callback = event.update.callback_query
        message = callback.message if callback else event.update.message
        if isinstance(message, Message) and message.chat.type == "private":
            await message.answer("پردازش درخواست ناموفق بود. دوباره تلاش کن.")

    router.include_router(make_group_router())
    router.include_router(make_automatic_router())
    router.include_router(make_tags_router())
    router.include_router(make_admin_tag_router())
    router.include_router(make_form_router())
    router.include_router(make_outbound_router(timezone=timezone))
    router.include_router(make_admin_traffic_router(timezone=timezone))
    router.include_router(make_multi_panel_router(timezone=timezone))
    router.include_router(make_pricing_router(timezone=timezone))
    router.include_router(make_monitoring_settings_router(timezone=timezone))
    return router
