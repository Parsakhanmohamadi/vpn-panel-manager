import secrets
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

from aiogram import Router
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, Message
from pydantic import SecretStr

from app.database.models import Panel
from app.handlers.panel_ui import answer_callback, delete_secret_message, render, time_text
from app.handlers.pricing import start_cost_report
from app.handlers.traffic_ui import details_heading, page_buttons, source_label, source_page_index, source_page_slice
from app.keyboards.panels import action, menu
from app.panels.base import PanelError, TrafficUnavailable, TwoFactorRequired
from app.services.report_layout import report_section
from app.services.group_reports import GroupReports
from app.services.panel_manager import PanelChanged, PanelManager
from app.services.pricing import PanelConsumption, PricingInput, traffic_counters
from app.services.traffic_service import (
    OutboundSnapshot, TrafficService, build_outbound_report, format_bytes,
)


class OutboundAction(CallbackData, prefix="ob"):
    nonce: str
    action: str
    item: int = 0


class OutboundState(StatesGroup):
    active = State()
    code = State()


@dataclass
class OutboundFlow:
    panel: Panel
    screen: int
    nonce: str = field(default_factory=lambda: secrets.token_hex(5))
    snapshot: OutboundSnapshot | None = None
    selected: frozenset[str] | None = None
    follow_defaults: bool = True
    source_page: int = 0
    report_page: int = 0
    report_after_read: bool = False
    open_cost_on_report: bool = False
    view: str = "select"

    def button(self, text: str, operation: str, item: int = 0) -> InlineKeyboardButton:
        return InlineKeyboardButton(
            text=text, callback_data=OutboundAction(nonce=self.nonce, action=operation, item=item).pack()
        )

    def back(self) -> list[InlineKeyboardButton]:
        return [action("↩️ جزئیات پنل", "detail", self.panel.id), action("✖️ لغو", "home")]


async def _show(
    message: Message, state: FSMContext, flow: OutboundFlow, text: str, *rows: list[InlineKeyboardButton],
) -> None:
    flow.screen = await render(message, text, menu(*rows, flow.back()), screen=flow.screen)
    await state.set_state(OutboundState.code if flow.view == "code" else OutboundState.active)
    await state.set_data({"outbound_flow": flow})


async def _show_selection(
    message: Message, state: FSMContext, flow: OutboundFlow, *, notice: str = "",
) -> None:
    assert flow.snapshot is not None and flow.selected is not None
    flow.view = "select"
    samples = flow.snapshot.samples
    flow.source_page = source_page_index(flow.source_page, len(samples))
    span = source_page_slice(flow.source_page)
    rows = []
    for index, sample in enumerate(samples[span], start=span.start):
        mark = "☑️" if sample.tag in flow.selected else "⬜"
        rows.append([flow.button(f"{mark} {source_label(sample.tag)}", "toggle", index)])
    navigation = page_buttons(flow.button, "source_page", flow.source_page, len(samples))
    if navigation:
        rows.append(navigation)
    missing = flow.selected - flow.snapshot.available
    if missing:
        rows.append([flow.button("حذف موارد ناموجود از انتخاب", "prune")])
    rows.append([flow.button("↩️ انتخاب‌های پیش‌فرض", "defaults"), flow.button("لغو انتخاب همه", "clear")])
    rows.append([flow.button("📊 مشاهده گزارش", "report"), flow.button("🔄 تازه‌سازی آمار", "refresh")])
    if flow.selected or flow.snapshot.defaults:
        label = "💾 ذخیره پیش‌فرض" if flow.selected else "پاک‌کردن پیش‌فرض"
        rows.append([flow.button(label, "save")])
    text = (
        f"📊 خروجی‌های {flow.panel.name}\n"
        f"خروجی‌های موردنظر را انتخاب کنید. تعداد انتخاب‌شده: {len(flow.selected)}"
    )
    if flow.follow_defaults and not flow.snapshot.defaults:
        text += "\nپیش‌فرض این پنل همهٔ خروجی‌های دارای آمار است."
    if missing:
        text += f"\nآمار {len(missing)} خروجی انتخاب‌شده در دسترس نیست."
    stale_defaults = flow.snapshot.defaults - flow.snapshot.available
    if stale_defaults:
        text += f"\nتعداد خروجی‌های پیش‌فرض بدون آمار: {len(stale_defaults)}"
    if notice:
        text += f"\n\n{notice}"
    await _show(message, state, flow, text, *rows)


async def _show_report(
    message: Message, state: FSMContext, flow: OutboundFlow, timezone: ZoneInfo,
) -> None:
    assert flow.snapshot is not None and flow.selected is not None
    flow.view = "report"
    report = build_outbound_report(flow.snapshot, flow.selected)
    entries = [(sample.tag, sample) for sample in report.samples]
    entries.extend((tag, None) for tag in sorted(report.missing))
    flow.report_page = source_page_index(flow.report_page, len(entries))
    text = [
        f"📊 گزارش خروجی‌های ثنایی\nپنل • {source_label(flow.panel.name)}",
    ]
    summary = [report_section("خلاصهٔ مصرف")]
    if report.total_bytes is None:
        summary.append("مجموع مصرف در دسترس نیست.")
    else:
        label = "مجموع مصرف خروجی‌های دارای آمار" if report.missing else "مجموع مصرف انتخاب‌شده"
        summary.append(f"{label}: {format_bytes(report.total_bytes)}")
    if report.missing:
        summary.append(f"⚠️ گزارش ناقص است. آمار {len(report.missing)} خروجی در دسترس نیست.")
    text.append("\n".join(summary))
    text.append("آغاز دورهٔ شمارنده‌های تجمعی مشخص نیست. ترافیک ثبت‌شده در چند خروجی ممکن است چند بار شمرده شود.")
    if entries:
        text.append(details_heading("جزئیات خروجی‌ها", flow.report_page, len(entries)))
    for tag, sample in entries[source_page_slice(flow.report_page)]:
        if sample is None:
            text.append(f"{report_section(source_label(tag))}\nآمار در دسترس نیست.")
        else:
            text.append(
                f"{report_section(source_label(tag))}\n"
                f"آپلود: {format_bytes(sample.upload_bytes)}\n"
                f"دانلود: {format_bytes(sample.download_bytes)}\n"
                f"مصرف کل: {format_bytes(sample.total_bytes)}\n"
                f"زمان دریافت: {time_text(sample.retrieved_at, timezone)}"
            )
    rows = []
    navigation = page_buttons(flow.button, "report_page", flow.report_page, len(entries))
    if navigation:
        rows.append(navigation)
    rows.append([flow.button("🔄 به‌روزرسانی گزارش", "refresh"), flow.button("↩️ بازگشت به انتخاب", "select")])
    rows.append([flow.button("💰 محاسبه هزینه", "cost")])
    await _show(message, state, flow, "\n\n".join(text), *rows)


async def _open_cost(
    message: Message, state: FSMContext, flow: OutboundFlow, manager: PanelManager,
) -> None:
    assert flow.snapshot is not None and flow.selected is not None
    report = build_outbound_report(flow.snapshot, flow.selected)
    measured_at = max(sample.retrieved_at for sample in flow.snapshot.samples)
    reading = PanelConsumption(flow.panel, report.total_bytes, not report.missing and report.total_bytes is not None,
                               counters=traffic_counters(report))
    flow.view = "report"
    flow.open_cost_on_report = False
    await state.set_data({"outbound_flow": flow})
    await start_cost_report(
        message, state, manager, PricingInput((reading,), measured_at), flow,
        flow.button("↩️ بازگشت به گزارش مصرف", "report_page", flow.report_page),
    )


async def _panel_changed(message: Message, state: FSMContext, flow: OutboundFlow) -> None:
    await state.clear()
    await render(
        message, "پنل یا انتخاب‌های پیش‌فرض تغییر کرده‌اند. برای دریافت آمار تازه، پنل را دوباره انتخاب کنید.",
        menu([action("↩️ انتخاب پنل", "traffic")], flow.back()), screen=flow.screen,
    )


async def _fetch(
    message: Message, state: FSMContext, flow: OutboundFlow, service: TrafficService,
    timezone: ZoneInfo, *, code: SecretStr | None = None,
) -> None:
    flow.nonce = secrets.token_hex(5)
    flow.snapshot = None
    flow.screen = await render(message, "در حال دریافت آمار خروجی‌های پنل…", screen=flow.screen)
    try:
        snapshot = await service.read_outbounds(flow.panel, code=code)
    except PanelChanged:
        await _panel_changed(message, state, flow)
        return
    except TwoFactorRequired:
        flow.view = "code"
        await _show(message, state, flow, "کد شش‌رقمی فعلی ورود دومرحله‌ای پنل را ارسال کنید.")
        return
    except PanelError as exc:
        await service.panels.report_error(f"پنل {flow.panel.id} — دریافت آمار یا فهرست منابع ناموفق بود.")
        flow.view = "error"
        await _show(message, state, flow, str(exc), [flow.button("🔄 تلاش دوباره", "refresh")])
        return
    flow.snapshot = snapshot
    flow.panel = snapshot.panel
    if flow.follow_defaults:
        flow.selected = snapshot.defaults or snapshot.available | (flow.selected or frozenset())
    if flow.report_after_read:
        await _show_report(message, state, flow, timezone)
    else:
        await _show_selection(message, state, flow)


async def start_outbound_report(
    message: Message, state: FSMContext, panel: Panel, manager: PanelManager, timezone: ZoneInfo,
    *, for_cost: bool = False,
) -> None:
    if panel.panel_type != "sanaei":
        await render(
            message, "گزارش خروجی برای این نوع پنل در دسترس نیست.",
            menu([action("↩️ جزئیات پنل", "detail", panel.id)]), screen=message.message_id,
        )
        return
    flow = OutboundFlow(panel, message.message_id, open_cost_on_report=for_cost)
    await _fetch(message, state, flow, TrafficService(manager), timezone)


def make_outbound_router(*, timezone: ZoneInfo) -> Router:
    router = Router(name="outbound-traffic")

    @router.callback_query(OutboundAction.filter())
    async def outbound_action(
        callback: CallbackQuery, callback_data: OutboundAction, state: FSMContext, panel_manager: PanelManager,
        group_reports: GroupReports,
    ) -> None:
        flow = (await state.get_data()).get("outbound_flow")
        if not isinstance(flow, OutboundFlow) or callback_data.nonce != flow.nonce:
            await callback.answer("این گزارش دیگر فعال نیست.", show_alert=True)
            return
        message = await answer_callback(callback)
        if message.message_id != flow.screen:
            return

        service = TrafficService(panel_manager)
        command, item = callback_data.action, callback_data.item
        if command == "refresh" and flow.view in {"select", "report", "error"}:
            if flow.view != "error":
                flow.report_after_read = flow.view == "report"
            await _fetch(message, state, flow, service, timezone)
            return

        snapshot = flow.snapshot
        if snapshot is None or flow.selected is None:
            return
        if flow.view == "select":
            if command == "toggle" and 0 <= item < len(snapshot.samples):
                flow.selected ^= frozenset({snapshot.samples[item].tag})
                flow.follow_defaults = False
            elif command == "source_page":
                flow.source_page = item
            elif command == "defaults":
                flow.selected = snapshot.defaults or snapshot.available
                flow.follow_defaults = True
            elif command == "clear":
                flow.selected = frozenset()
                flow.follow_defaults = False
            elif command == "prune":
                flow.selected &= snapshot.available
                flow.follow_defaults = False
            elif command == "save":
                try:
                    flow.snapshot = await service.save_outbound_defaults(snapshot, flow.selected)
                except TrafficUnavailable as exc:
                    await _show_selection(message, state, flow, notice=str(exc))
                except PanelChanged:
                    await _panel_changed(message, state, flow)
                else:
                    await group_reports.audit(callback.from_user.id, "پیش‌فرض اوت‌باندها را تغییر داد", flow.panel.id)
                    flow.panel = flow.snapshot.panel
                    await _show_selection(message, state, flow, notice="پیش‌فرض این پنل به‌روز شد.")
                return
            elif command == "report":
                if not flow.selected:
                    await _show_selection(message, state, flow, notice="دست‌کم یک خروجی انتخاب کنید.")
                    return
                try:
                    await service.ensure_current(flow.panel)
                except PanelChanged:
                    await _panel_changed(message, state, flow)
                else:
                    flow.report_page = 0
                    if flow.open_cost_on_report:
                        await _open_cost(message, state, flow, panel_manager)
                    else:
                        await _show_report(message, state, flow, timezone)
                return
            else:
                return
            await _show_selection(message, state, flow)
        elif flow.view == "report":
            if command == "cost":
                await _open_cost(message, state, flow, panel_manager)
                return
            if command == "select":
                await _show_selection(message, state, flow)
                return
            if command == "report_page":
                flow.report_page = item
            else:
                return
            await _show_report(message, state, flow, timezone)

    @router.message(OutboundState.code)
    async def outbound_code(message: Message, state: FSMContext, panel_manager: PanelManager) -> None:
        flow = (await state.get_data()).get("outbound_flow")
        if not isinstance(flow, OutboundFlow):
            return
        await delete_secret_message(message)
        code = (message.text or "").strip().translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
        if len(code) != 6 or not code.isascii() or not code.isdecimal():
            await _show(message, state, flow, "کد باید شش رقم داشته باشد.")
            return
        await _fetch(message, state, flow, TrafficService(panel_manager), timezone, code=SecretStr(code))

    return router
