import secrets
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

from aiogram import Router
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, Message
from pydantic import SecretStr

from app.config import TrafficUnitMode
from app.database.models import Panel
from app.handlers.panel_form import panel_label
from app.handlers.panel_ui import answer_callback, delete_secret_message, render, time_text
from app.keyboards.panels import action, menu
from app.panels.base import PanelError, TrafficUnavailable, TwoFactorRequired
from app.services.panel_manager import PanelChanged, PanelManager
from app.services.traffic_service import (
    OutboundSnapshot, TrafficScale, TrafficService, build_outbound_report, format_bytes, unit_label,
)

_PANEL_PAGE_SIZE = 8
_SOURCE_PAGE_SIZE = 6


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
    source_page: int = 0
    report_page: int = 0
    report_after_read: bool = False
    scale: TrafficScale | None = None
    view: str = "select"

    def button(self, text: str, operation: str, item: int = 0) -> InlineKeyboardButton:
        return InlineKeyboardButton(
            text=text, callback_data=OutboundAction(nonce=self.nonce, action=operation, item=item).pack()
        )

    def back(self) -> list[InlineKeyboardButton]:
        return [action("↩️ جزئیات پنل", "detail", self.panel.id), action("✖️ لغو", "home")]


def _tag_text(tag: str) -> str:
    text = " ".join(tag.splitlines())
    return text if len(text) <= 120 else f"{text[:119]}…"


def _page_buttons(flow: OutboundFlow, operation: str, page: int, total: int) -> list[InlineKeyboardButton]:
    buttons = []
    if page:
        buttons.append(flow.button("◀️ قبلی", operation, page - 1))
    if (page + 1) * _SOURCE_PAGE_SIZE < total:
        buttons.append(flow.button("بعدی ▶️", operation, page + 1))
    return buttons


def _page_index(page: int, count: int) -> int:
    return max(0, min(page, (count - 1) // _SOURCE_PAGE_SIZE))


async def show_outbound_panels(message: Message, manager: PanelManager, page: int) -> None:
    panels, total, page = await manager.page(page, _PANEL_PAGE_SIZE, panel_type="sanaei")
    rows = [
        [action(f"{panel.name} | {panel_label(panel.panel_type, panel.panel_version)}", "traffic", panel.id)]
        for panel in panels
    ]
    navigation = []
    if page:
        navigation.append(action("◀️ قبلی", "traffic_page", page - 1))
    if (page + 1) * _PANEL_PAGE_SIZE < total:
        navigation.append(action("بعدی ▶️", "traffic_page", page + 1))
    if navigation:
        rows.append(navigation)
    rows.append([action("↩️ منوی اصلی", "home")])
    text = "📊 یک پنل ثنایی را برای گزارش مصرف انتخاب کنید." if panels else "پنل ثنایی ثبت نشده است."
    await render(message, text, menu(*rows), screen=message.message_id)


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
    flow.source_page = _page_index(flow.source_page, len(samples))
    start = flow.source_page * _SOURCE_PAGE_SIZE
    rows = []
    for index, sample in enumerate(samples[start : start + _SOURCE_PAGE_SIZE], start=start):
        mark = "☑️" if sample.tag in flow.selected else "⬜"
        rows.append([flow.button(f"{mark} {_tag_text(sample.tag)}", "toggle", index)])
    navigation = _page_buttons(flow, "source_page", flow.source_page, len(samples))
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
    if missing:
        text += f"\nآمار {len(missing)} خروجی انتخاب‌شده در دسترس نیست."
    stale_defaults = flow.snapshot.defaults - flow.snapshot.available
    if stale_defaults:
        text += f"\nتعداد خروجی‌های پیش‌فرض بدون آمار: {len(stale_defaults)}"
    if notice:
        text += f"\n\n{notice}"
    await _show(message, state, flow, text, *rows)


async def _show_report(
    message: Message, state: FSMContext, flow: OutboundFlow, mode: TrafficUnitMode, timezone: ZoneInfo,
) -> None:
    assert flow.snapshot is not None and flow.selected is not None
    flow.view = "report"
    report = build_outbound_report(flow.snapshot, flow.selected)
    entries = [(sample.tag, sample) for sample in report.samples]
    entries.extend((tag, None) for tag in sorted(report.missing))
    flow.report_page = _page_index(flow.report_page, len(entries))
    start = flow.report_page * _SOURCE_PAGE_SIZE
    text = [
        f"📊 گزارش خروجی‌های {flow.panel.name}",
        "منبع: شمارنده‌های تجمعی Outbound در ثنایی. شروع دوره در پاسخ پنل مشخص نیست.",
    ]
    if report.total_bytes is None:
        text.append("مجموع مصرف در دسترس نیست.")
    else:
        label = "مجموع مصرف خروجی‌های دارای آمار" if report.missing else "مجموع مصرف انتخاب‌شده"
        text.append(f"{label}: {format_bytes(report.total_bytes, mode, flow.scale)}")
    if report.missing:
        text.append(f"⚠️ گزارش ناقص است. آمار {len(report.missing)} خروجی در دسترس نیست.")
    text.append("اگر یک ترافیک در چند خروجی ثبت شده باشد، ممکن است در مجموع چند بار شمرده شود.")
    for tag, sample in entries[start : start + _SOURCE_PAGE_SIZE]:
        if sample is None:
            text.append(f"{_tag_text(tag)}\nآمار در دسترس نیست.")
        else:
            text.append(
                f"{_tag_text(tag)}\n"
                f"آپلود: {format_bytes(sample.upload_bytes, mode, flow.scale)} | "
                f"دانلود: {format_bytes(sample.download_bytes, mode, flow.scale)}\n"
                f"مصرف کل: {format_bytes(sample.total_bytes, mode, flow.scale)}\n"
                f"زمان دریافت: {time_text(sample.retrieved_at, timezone)}"
            )
    rows = []
    navigation = _page_buttons(flow, "report_page", flow.report_page, len(entries))
    if navigation:
        rows.append(navigation)
    rows.append(
        [flow.button("خودکار", "unit")]
        + [flow.button(unit_label(mode, scale), "unit", number) for number, scale in enumerate(TrafficScale, start=1)]
    )
    rows.append([flow.button("🔄 به‌روزرسانی گزارش", "refresh"), flow.button("↩️ بازگشت به انتخاب", "select")])
    await _show(message, state, flow, "\n\n".join(text), *rows)


async def _panel_changed(message: Message, state: FSMContext, flow: OutboundFlow) -> None:
    await state.clear()
    await render(
        message, "پنل یا انتخاب‌های پیش‌فرض تغییر کرده‌اند. برای دریافت آمار تازه، پنل را دوباره انتخاب کنید.",
        menu([action("↩️ انتخاب پنل", "traffic")], flow.back()), screen=flow.screen,
    )


async def _fetch(
    message: Message, state: FSMContext, flow: OutboundFlow, service: TrafficService,
    mode: TrafficUnitMode, timezone: ZoneInfo, *, code: SecretStr | None = None,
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
        flow.view = "error"
        await _show(message, state, flow, str(exc), [flow.button("🔄 تلاش دوباره", "refresh")])
        return
    flow.snapshot = snapshot
    flow.panel = snapshot.panel
    if flow.selected is None:
        flow.selected = snapshot.defaults
    if flow.report_after_read:
        await _show_report(message, state, flow, mode, timezone)
    else:
        await _show_selection(message, state, flow)


async def start_outbound_report(
    message: Message, state: FSMContext, panel: Panel, manager: PanelManager, mode: TrafficUnitMode, timezone: ZoneInfo,
) -> None:
    if panel.panel_type != "sanaei":
        await render(
            message, "گزارش مصرف مدیران پاسارگارد در مرحلهٔ بعد اضافه می‌شود.",
            menu([action("↩️ جزئیات پنل", "detail", panel.id)]), screen=message.message_id,
        )
        return
    await _fetch(message, state, OutboundFlow(panel, message.message_id), TrafficService(manager), mode, timezone)


def make_outbound_router(*, mode: TrafficUnitMode, timezone: ZoneInfo) -> Router:
    router = Router(name="outbound-traffic")

    @router.callback_query(OutboundAction.filter())
    async def outbound_action(
        callback: CallbackQuery, callback_data: OutboundAction, state: FSMContext, panel_manager: PanelManager,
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
            await _fetch(message, state, flow, service, mode, timezone)
            return

        snapshot = flow.snapshot
        if snapshot is None or flow.selected is None:
            return
        if flow.view == "select":
            if command == "toggle" and 0 <= item < len(snapshot.samples):
                flow.selected ^= frozenset({snapshot.samples[item].tag})
            elif command == "source_page":
                flow.source_page = item
            elif command == "defaults":
                flow.selected = snapshot.defaults
            elif command == "clear":
                flow.selected = frozenset()
            elif command == "prune":
                flow.selected &= snapshot.available
            elif command == "save":
                try:
                    flow.snapshot = await service.save_outbound_defaults(snapshot, flow.selected)
                except TrafficUnavailable as exc:
                    await _show_selection(message, state, flow, notice=str(exc))
                except PanelChanged:
                    await _panel_changed(message, state, flow)
                else:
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
                    await _show_report(message, state, flow, mode, timezone)
                return
            else:
                return
            await _show_selection(message, state, flow)
        elif flow.view == "report":
            if command == "select":
                await _show_selection(message, state, flow)
                return
            if command == "report_page":
                flow.report_page = item
            elif command == "unit" and 0 <= item <= len(TrafficScale):
                flow.scale = tuple(TrafficScale)[item - 1] if item else None
            else:
                return
            await _show_report(message, state, flow, mode, timezone)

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
        await _fetch(message, state, flow, TrafficService(panel_manager), mode, timezone, code=SecretStr(code))

    return router
