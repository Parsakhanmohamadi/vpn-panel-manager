from datetime import UTC, datetime
import secrets
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

from aiogram import Router
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, Message

from app.database.models import Panel
from app.handlers.panel_ui import answer_callback, render, time_text
from app.handlers.pricing import start_cost_report
from app.handlers.traffic_ui import ADMIN_SCOPE_TEXT, details_heading, page_buttons, source_label, source_page_index, source_page_slice
from app.keyboards.panels import action, menu
from app.panels.base import PanelError
from app.services.report_layout import report_section
from app.services.group_reports import GroupReports
from app.services.panel_manager import PanelChanged, PanelManager
from app.services.pricing import PanelConsumption, PricingInput, traffic_counters
from app.services.traffic_service import AdminSnapshot, AdminUsage, TrafficService, format_bytes



class AdminAction(CallbackData, prefix="ad"):
    nonce: str
    action: str
    item: int = 0


class AdminReportState(StatesGroup):
    active = State()


@dataclass
class AdminFlow:
    panel: Panel
    screen: int
    nonce: str = field(default_factory=lambda: secrets.token_hex(5))
    snapshot: AdminSnapshot | None = None
    selected: frozenset[int] = frozenset()
    report: AdminUsage | None = None
    source_page: int = 0
    report_page: int = 0
    open_cost_on_report: bool = False
    view: str = "select"

    def button(self, text: str, operation: str, item: int = 0) -> InlineKeyboardButton:
        return InlineKeyboardButton(
            text=text, callback_data=AdminAction(nonce=self.nonce, action=operation, item=item).pack(),
        )

    def back(self) -> list[InlineKeyboardButton]:
        return [action("↩️ جزئیات پنل", "detail", self.panel.id), action("✖️ لغو", "home")]


async def _show(
    message: Message, state: FSMContext, flow: AdminFlow, text: str, *rows: list[InlineKeyboardButton],
) -> None:
    flow.screen = await render(message, text, menu(*rows, flow.back()), screen=flow.screen)
    await state.set_state(AdminReportState.active)
    await state.set_data({"admin_flow": flow})


async def _panel_changed(message: Message, state: FSMContext, flow: AdminFlow) -> None:
    await state.clear()
    await render(
        message, "پنل یا انتخاب‌های پیش‌فرض تغییر کرده‌اند. پنل را دوباره انتخاب کنید.",
        menu([action("↩️ انتخاب پنل", "traffic")], flow.back()), screen=flow.screen,
    )


async def _show_selection(
    message: Message, state: FSMContext, flow: AdminFlow, *, notice: str = "",
) -> None:
    assert flow.snapshot is not None
    flow.view = "select"
    directory = flow.snapshot.directory
    flow.source_page = source_page_index(flow.source_page, len(directory.admins))
    span = source_page_slice(flow.source_page)
    rows = []
    for index, admin in enumerate(directory.admins[span], start=span.start):
        mark = "☑️" if admin.id in flow.selected else "⬜"
        rows.append([flow.button(f"{mark} {source_label(admin.username)}", "toggle", index)])
    navigation = page_buttons(flow.button, "source_page", flow.source_page, len(directory.admins))
    if navigation:
        rows.append(navigation)
    if directory.admins:
        rows.append([flow.button("انتخاب همه", "all"), flow.button("لغو انتخاب همه", "clear")])
        rows.append([flow.button("✅ تأیید انتخاب", "report"), flow.button("انتخاب‌های پیش‌فرض", "defaults")])
    if len(directory.admins) == 1:
        rows.append([flow.button("📊 گزارش همین ادمین", "single")])
    if flow.selected or flow.snapshot.defaults:
        label = "💾 ذخیره پیش‌فرض" if flow.selected else "پاک‌کردن پیش‌فرض"
        rows.append([flow.button(label, "save")])
    rows.append([flow.button("🔄 به‌روزرسانی فهرست", "directory")])

    lines = [f"👥 ادمین‌های {flow.panel.name}", ADMIN_SCOPE_TEXT[directory.scope]]
    if directory.admins:
        lines.append(f"تعداد انتخاب‌شده: {len(flow.selected)}")
    else:
        lines.append("ادمین دارای شناسهٔ قابل مشاهده‌ای پیدا نشد.")
    stale = flow.snapshot.defaults - flow.snapshot.available
    if stale:
        lines.append(f"{len(stale)} ادمین پیش‌فرض دیگر قابل مشاهده نیست و وارد انتخاب نشده است.")
    if notice:
        lines.append(notice)
    await _show(message, state, flow, "\n\n".join(lines), *rows)


async def _read_directory(message: Message, state: FSMContext, flow: AdminFlow, service: TrafficService) -> None:
    first_read = flow.snapshot is None
    flow.nonce = secrets.token_hex(5)
    flow.screen = await render(message, "در حال دریافت فهرست ادمین‌های پاسارگارد…", screen=flow.screen)
    try:
        snapshot = await service.read_admins(flow.panel)
    except PanelChanged:
        await _panel_changed(message, state, flow)
        return
    except PanelError as exc:
        await service.panels.report_error(f"پنل {flow.panel.id} — دریافت آمار یا فهرست منابع ناموفق بود.")
        flow.view = "directory_error"
        await _show(message, state, flow, str(exc), [flow.button("🔄 تلاش دوباره", "directory")])
        return
    previous = snapshot.defaults if first_read else flow.selected
    flow.selected = previous & snapshot.available
    flow.snapshot = snapshot
    flow.panel = snapshot.panel
    notice = ""
    if not first_read and previous - flow.selected:
        notice = "بعضی ادمین‌های انتخاب‌شده دیگر قابل مشاهده نیستند و از انتخاب کنار گذاشته شدند."
    await _show_selection(message, state, flow, notice=notice)


async def _show_report(
    message: Message, state: FSMContext, flow: AdminFlow, timezone: ZoneInfo,
) -> None:
    assert flow.report is not None
    flow.view = "report"
    report = flow.report
    entries = [(sample.admin.id, sample) for sample in report.samples]
    entries.extend((admin_id, None) for admin_id in sorted(report.missing))
    flow.report_page = source_page_index(flow.report_page, len(entries))
    lines = [
        f"📊 گزارش مصرف پاسارگارد\nپنل • {source_label(flow.panel.name)}",
    ]
    summary = [report_section("خلاصهٔ مصرف")]
    total = report.total_bytes
    if total is None:
        summary.append("مجموع مصرف در دسترس نیست.")
    else:
        label = "مجموع مصرف ادمین‌های دارای آمار" if report.unavailable else "مجموع مصرف انتخاب‌شده"
        summary.append(f"{label}: {format_bytes(total)}")
    if report.unavailable:
        summary.append(f"⚠️ گزارش ناقص است. آمار {report.unavailable} ادمین در دسترس نیست.")
    lines.append("\n".join(summary))
    lines.append(f"{ADMIN_SCOPE_TEXT[report.scope]}\nآغاز دورهٔ شمارنده‌های مصرف جاری در پنل اعلام نمی‌شود.")
    if entries:
        lines.append(details_heading("جزئیات ادمین‌ها", flow.report_page, len(entries)))
    for admin_id, sample in entries[source_page_slice(flow.report_page)]:
        if sample is None:
            lines.append(f"شناسهٔ {admin_id}\nادمین در پاسخ فعلی قابل مشاهده نیست.")
            continue
        usage = format_bytes(sample.used_bytes) if sample.used_bytes is not None else "در دسترس نیست"
        lines.append(
            f"{report_section(source_label(sample.admin.username))}\nمصرف جاری: {usage}\n"
            f"زمان دریافت: {time_text(sample.retrieved_at, timezone)}"
        )
    rows = []
    navigation = page_buttons(flow.button, "report_page", flow.report_page, len(entries))
    if navigation:
        rows.append(navigation)
    rows.append([flow.button("🔄 به‌روزرسانی گزارش", "refresh"), flow.button("↩️ بازگشت به انتخاب", "directory")])
    rows.append([flow.button("💰 محاسبه هزینه", "cost")])
    await _show(message, state, flow, "\n\n".join(lines), *rows)


async def _open_cost(
    message: Message, state: FSMContext, flow: AdminFlow, manager: PanelManager,
) -> None:
    assert flow.report is not None
    report = flow.report
    measured_at = max((sample.retrieved_at for sample in report.samples), default=datetime.now(UTC))
    reading = PanelConsumption(flow.panel, report.total_bytes, not report.unavailable and report.total_bytes is not None,
                               counters=traffic_counters(report))
    flow.view = "report"
    flow.open_cost_on_report = False
    await state.set_data({"admin_flow": flow})
    await start_cost_report(
        message, state, manager, PricingInput((reading,), measured_at), flow,
        flow.button("↩️ بازگشت به گزارش مصرف", "report_page", flow.report_page),
    )


async def _read_usage(
    message: Message, state: FSMContext, flow: AdminFlow, service: TrafficService,
    timezone: ZoneInfo,
) -> None:
    flow.nonce = secrets.token_hex(5)
    flow.report = None
    flow.screen = await render(message, "در حال دریافت مصرف ادمین‌های انتخاب‌شده…", screen=flow.screen)
    try:
        flow.report = await service.read_admin_usage(flow.panel, flow.selected)
    except PanelChanged:
        await _panel_changed(message, state, flow)
    except PanelError as exc:
        await service.panels.report_error(f"پنل {flow.panel.id} — دریافت آمار یا فهرست منابع ناموفق بود.")
        flow.view = "report_error"
        await _show(message, state, flow, str(exc), [flow.button("🔄 تلاش دوباره", "refresh")],
                    [flow.button("↩️ بازگشت به انتخاب", "directory")])
    else:
        if flow.open_cost_on_report:
            await _open_cost(message, state, flow, service.panels)
        else:
            await _show_report(message, state, flow, timezone)


async def start_admin_report(
    message: Message, state: FSMContext, panel: Panel, manager: PanelManager, *, for_cost: bool = False,
) -> None:
    flow = AdminFlow(panel, message.message_id, open_cost_on_report=for_cost)
    await _read_directory(message, state, flow, TrafficService(manager))


def make_admin_traffic_router(*, timezone: ZoneInfo) -> Router:
    router = Router(name="admin-traffic")

    @router.callback_query(AdminAction.filter())
    async def admin_action(
        callback: CallbackQuery, callback_data: AdminAction, state: FSMContext, panel_manager: PanelManager,
        group_reports: GroupReports,
    ) -> None:
        flow = (await state.get_data()).get("admin_flow")
        if not isinstance(flow, AdminFlow) or callback_data.nonce != flow.nonce:
            await callback.answer("این گزارش دیگر فعال نیست.", show_alert=True)
            return
        message = await answer_callback(callback)
        if message.message_id != flow.screen:
            return

        service = TrafficService(panel_manager)
        command, item = callback_data.action, callback_data.item
        if command == "directory":
            await _read_directory(message, state, flow, service)
            return
        if flow.view in {"report", "report_error"} and command == "refresh":
            await _read_usage(message, state, flow, service, timezone)
            return
        if flow.view == "report":
            if command == "cost":
                await _open_cost(message, state, flow, panel_manager)
                return
            if command == "report_page":
                flow.report_page = item
            else:
                return
            await _show_report(message, state, flow, timezone)
            return

        snapshot = flow.snapshot
        if flow.view != "select" or snapshot is None:
            return
        admins = snapshot.directory.admins
        if command == "toggle" and 0 <= item < len(admins):
            flow.selected ^= frozenset({admins[item].id})
        elif command == "source_page":
            flow.source_page = item
        elif command == "all":
            flow.selected = snapshot.available
        elif command == "clear":
            flow.selected = frozenset()
        elif command == "defaults":
            flow.selected = snapshot.defaults & snapshot.available
        elif command == "save":
            try:
                flow.snapshot = await service.save_admin_defaults(snapshot, flow.selected)
            except PanelChanged:
                await _panel_changed(message, state, flow)
            except PanelError as exc:
                await _show_selection(message, state, flow, notice=str(exc))
            else:
                await group_reports.audit(callback.from_user.id, "پیش‌فرض مدیران را تغییر داد", flow.panel.id)
                flow.panel = flow.snapshot.panel
                flow.nonce = secrets.token_hex(5)
                await _show_selection(message, state, flow, notice="پیش‌فرض این پنل به‌روز شد.")
            return
        elif command in {"report", "single"}:
            if command == "single" and len(admins) == 1:
                flow.selected = frozenset({admins[0].id})
            if not flow.selected:
                await _show_selection(message, state, flow, notice="دست‌کم یک ادمین انتخاب کنید.")
            else:
                flow.report_page = 0
                await _read_usage(message, state, flow, service, timezone)
            return
        else:
            return
        await _show_selection(message, state, flow)

    return router
