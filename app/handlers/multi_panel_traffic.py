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
from app.handlers.panel_form import panel_label
from app.handlers.panel_ui import answer_callback, delete_secret_message, render, time_text
from app.handlers.pricing import start_cost_report
from app.handlers.traffic_ui import (
    ADMIN_SCOPE_TEXT, details_heading, page_buttons, source_label, source_page_index, source_page_slice,
)
from app.keyboards.panels import action, menu
from app.panels.base import PanelError, TwoFactorRequired, UnsupportedCapability
from app.services.report_layout import report_section
from app.services.multi_panel_traffic import MultiPanelReport, MultiPanelTrafficService, PanelTrafficResult, TrafficSelection
from app.services.panel_manager import PanelChanged, PanelManager
from app.services.panel_tags import PanelTags
from app.services.pricing import PanelConsumption, PricingInput, traffic_counters
from app.services.security import CredentialProtectionError
from app.services.traffic_service import AdminUsage, OutboundReport, TrafficService, format_bytes


class BatchAction(CallbackData, prefix="bt"):
    nonce: str
    action: str
    item: int = 0


class BatchState(StatesGroup):
    active = State()
    code = State()


@dataclass
class BatchFlow:
    panels: tuple[Panel, ...]
    screen: int
    selected: frozenset[int] = frozenset()
    nonce: str = field(default_factory=lambda: secrets.token_hex(5))
    choices: dict[int, frozenset[str] | None] = field(default_factory=dict)
    setup_index: int = 0
    panel_page: int = 0
    catalog: tuple[tuple[str, str], ...] = ()
    catalog_notice: str = ""
    source_page: int = 0
    sources: frozenset[str] = frozenset()
    report: MultiPanelReport | None = None
    open_cost_on_report: bool = False
    report_page: int = 0
    detail_index: int = 0
    detail_page: int = 0
    code_panel: int = 0
    view: str = "panels"
    tag_id: int | None = None
    tag_name: str | None = None
    tag_sources: dict[int, frozenset[str] | None] = field(default_factory=dict)

    @property
    def chosen(self) -> tuple[Panel, ...]:
        return tuple(panel for panel in self.panels if panel.id in self.selected)

    @property
    def current(self) -> Panel:
        return self.chosen[self.setup_index]

    def button(self, text: str, operation: str, item: int = 0) -> InlineKeyboardButton:
        return InlineKeyboardButton(
            text=text, callback_data=BatchAction(nonce=self.nonce, action=operation, item=item).pack(),
        )


def _panel_label(panel: Panel) -> str:
    return f"{panel.name} | {panel_label(panel.panel_type, panel.panel_version)}"


async def _show(
    message: Message, state: FSMContext, flow: BatchFlow, text: str, *rows: list[InlineKeyboardButton],
) -> None:
    flow.screen = await render(
        message, text, menu(*rows, [action("✖️ لغو عملیات", "home")]), screen=flow.screen,
    )
    await state.set_state(BatchState.code if flow.view.startswith("code_") else BatchState.active)
    await state.set_data({"batch_flow": flow})


async def _show_panels(message: Message, state: FSMContext, flow: BatchFlow, *, notice: str = "") -> None:
    flow.view = "panels"
    flow.panel_page = source_page_index(flow.panel_page, len(flow.panels))
    span = source_page_slice(flow.panel_page)
    rows = []
    for index, panel in enumerate(flow.panels[span], start=span.start):
        mark = "☑️" if panel.id in flow.selected else "⬜"
        rows.append([flow.button(f"{mark} {_panel_label(panel)}", "panel", index)])
    navigation = page_buttons(flow.button, "panel_page", flow.panel_page, len(flow.panels))
    if navigation:
        rows.append(navigation)
    back_action = "cost" if flow.open_cost_on_report else "traffic"
    rows.extend([
        [flow.button("انتخاب همه", "all"), flow.button("لغو انتخاب همه", "clear")],
        [flow.button("✅ تأیید و ادامه", "setup")],
        [action("↩️ روش گزارش", back_action)],
    ])
    text = f"📊 پنل‌های گزارش را انتخاب کنید.\nتعداد انتخاب‌شده: {len(flow.selected)}"
    if notice:
        text += f"\n{notice}"
    await _show(message, state, flow, text, *rows)


async def start_multi_panel_report(
    message: Message, state: FSMContext, manager: PanelManager, *, all_panels: bool, for_cost: bool = False,
) -> None:
    panels = tuple(await manager.list_panels())
    if not panels:
        await render(
            message, "پنلی ثبت نشده است.", menu([action("↩️ روش گزارش", "cost" if for_cost else "traffic")]), screen=message.message_id,
        )
        return
    selected = frozenset(panel.id for panel in panels) if all_panels else frozenset()
    await _show_panels(message, state, BatchFlow(panels, message.message_id, selected, open_cost_on_report=for_cost))


async def start_tag_cost(message: Message, state: FSMContext, manager: PanelManager, tag_id: int) -> None:
    tag = await PanelTags(manager.sessions).get(tag_id)
    members = await PanelTags(manager.sessions).members(tag_id) if tag is not None else []
    panels = tuple(panel for panel, _ in members)
    if not panels:
        await render(
            message, "پنل ثنایی یا ادمین پاسارگاردی با این تگ پیدا نشد.",
            menu([action("↩️ انتخاب تگ", "cost_tags")]), screen=message.message_id,
        )
        return
    flow = BatchFlow(
        panels, message.message_id, frozenset(panel.id for panel in panels),
        open_cost_on_report=True, tag_id=tag.id, tag_name=tag.name,
        tag_sources={panel.id: sources for panel, sources in members},
    )
    await _show_setup(message, state, flow)


async def _show_setup(message: Message, state: FSMContext, flow: BatchFlow) -> None:
    flow.view = "setup"
    panel = flow.current
    terms = "ادمین‌ها" if panel.panel_type == "pasarguard" else "خروجی‌ها"
    rows = [
        [flow.button("استفاده از پیش‌فرض این پنل", "default"), flow.button(f"انتخاب {terms}", "catalog")],
        [flow.button("استفاده از پیش‌فرض همهٔ پنل‌ها", "defaults_all")],
    ]
    text = f"🖥 {_panel_label(panel)}\nپنل {flow.setup_index + 1} از {len(flow.chosen)}\nمنابع مصرف را مشخص کنید."
    tagged_admins = flow.tag_sources.get(panel.id)
    if tagged_admins is not None:
        text += f"\n{len(tagged_admins)} ادمینِ همین تگ در محاسبه وارد می‌شوند."
        rows[0] = [flow.button("استفاده از ادمین‌های همین تگ", "default")]
    if panel.id in flow.choices and tagged_admins is None:
        previous = flow.choices[panel.id]
        choice = "پیش‌فرض پنل" if previous is None else f"{len(previous)} منبع انتخاب‌شده"
        text += f"\nانتخاب فعلی: {choice}"
        rows.insert(1, [flow.button("ادامه با انتخاب فعلی", "keep")])
    navigation = ([action("↩️ انتخاب تگ", "cost_tags")] if flow.tag_id is not None
                  else [flow.button("↩️ انتخاب پنل‌ها", "panels")])
    if flow.setup_index:
        navigation.append(flow.button("◀️ پنل قبلی", "previous"))
    rows.append(navigation)
    await _show(message, state, flow, text, *rows)


async def _show_confirmation(message: Message, state: FSMContext, flow: BatchFlow) -> None:
    flow.view = "confirm"
    tag_count = sum(len(ids) for ids in flow.tag_sources.values() if ids is not None)
    default_count = sum(
        flow.choices[panel.id] is None and flow.tag_sources.get(panel.id) is None for panel in flow.chosen
    )
    heading = f"تگ «{flow.tag_name}»\n" if flow.tag_id is not None else ""
    origin = action("↩️ انتخاب تگ", "cost_tags") if flow.tag_id is not None else flow.button("↩️ انتخاب پنل‌ها", "panels")
    back = [flow.button("↩️ پنل قبلی", "previous"), origin]
    await _show(
        message, state, flow,
        f"{heading}📊 {len(flow.chosen)} پنل برای خواندن آماده‌اند.\nپنل با منابع پیش‌فرض: {default_count}\n"
        f"پنل با منابع انتخابی: {len(flow.chosen) - default_count}"
        + (f"\nادمین‌های پاسارگارد با این تگ: {tag_count}" if tag_count else ""),
        [flow.button("✅ دریافت گزارش", "run")],
        back,
    )


async def _advance(message: Message, state: FSMContext, flow: BatchFlow) -> None:
    if flow.setup_index + 1 == len(flow.chosen):
        await _show_confirmation(message, state, flow)
    else:
        flow.setup_index += 1
        await _show_setup(message, state, flow)


async def _show_sources(message: Message, state: FSMContext, flow: BatchFlow, *, notice: str = "") -> None:
    flow.view = "sources"
    flow.source_page = source_page_index(flow.source_page, len(flow.catalog))
    span = source_page_slice(flow.source_page)
    rows = []
    for index, (identifier, name) in enumerate(flow.catalog[span], start=span.start):
        mark = "☑️" if identifier in flow.sources else "⬜"
        rows.append([flow.button(f"{mark} {source_label(name)}", "source", index)])
    navigation = page_buttons(flow.button, "source_page", flow.source_page, len(flow.catalog))
    if navigation:
        rows.append(navigation)
    if flow.catalog:
        if flow.current.panel_type == "pasarguard":
            rows.append([flow.button("انتخاب همه", "source_all"), flow.button("لغو انتخاب همه", "source_clear")])
        else:
            rows.append([flow.button("لغو انتخاب همه", "source_clear")])
        rows.append([flow.button("✅ تأیید منابع این پنل", "source_confirm")])
    rows.append([flow.button("استفاده از پیش‌فرض این پنل", "default"), flow.button("↩️ بازگشت", "back_setup")])
    text = f"🖥 {_panel_label(flow.current)}\nتعداد منابع انتخاب‌شده: {len(flow.sources)}"
    for extra in (flow.catalog_notice, notice):
        if extra:
            text += f"\n{extra}"
    await _show(message, state, flow, text, *rows)


async def _load_catalog(
    message: Message, state: FSMContext, flow: BatchFlow, service: TrafficService, *, code: SecretStr | None = None,
) -> None:
    panel = flow.current
    flow.screen = await render(message, "در حال دریافت منابع مصرف پنل…", screen=flow.screen)
    try:
        if panel.panel_type == "sanaei":
            snapshot = await service.read_outbounds(panel, code=code)
            catalog = tuple((sample.tag, sample.tag) for sample in snapshot.samples)
            notice = "فهرست شامل خروجی‌هایی است که ردیف آماری دارند."
        elif panel.panel_type == "pasarguard":
            snapshot = await service.read_admins(panel)
            catalog = tuple((str(admin.id), admin.username) for admin in snapshot.directory.admins)
            notice = ADMIN_SCOPE_TEXT[snapshot.directory.scope]
        else:
            raise UnsupportedCapability("این نوع پنل در گزارش ترکیبی پشتیبانی نمی‌شود.")
    except TwoFactorRequired:
        flow.view = "code_catalog"
        await _show(message, state, flow, "کد شش‌رقمی فعلی پنل را ارسال کنید.",
                    [flow.button("↩️ بازگشت", "back_setup")])
        return
    except PanelChanged:
        error = "تنظیمات پنل تغییر کرده است. گزارش تازه‌ای شروع کنید."
    except CredentialProtectionError:
        error = "خواندن اطلاعات محلی این پنل ممکن نشد."
    except PanelError as exc:
        error = str(exc)
    else:
        flow.catalog, flow.catalog_notice = catalog, notice
        flow.sources = (flow.choices.get(panel.id) or frozenset()) & {identifier for identifier, _ in catalog}
        flow.source_page = 0
        await _show_sources(message, state, flow)
        return
    flow.view = "catalog_error"
    await _show(
        message, state, flow, error,
        [flow.button("🔄 تلاش دوباره", "catalog"), flow.button("استفاده از پیش‌فرض این پنل", "default")],
        [flow.button("↩️ بازگشت", "back_setup")],
    )


def _result_header(result: PanelTrafficResult, tz: ZoneInfo) -> str:
    total = result.total_bytes
    panel = result.selection.panel
    text = f"{report_section(source_label(panel.name))}\n{panel_label(panel.panel_type, panel.panel_version)}\n"
    if total is None:
        text += f"🔴 آمار در دسترس نیست. {result.error or 'هیچ منبع انتخاب‌شده‌ای آمار معتبر ندارد.'}"
    else:
        label = "🟢 مصرف پنل" if result.complete else "⚠️ مجموع ناقص پنل"
        text += f"{label}: {format_bytes(total)}"
    if isinstance(result.usage, AdminUsage):
        text += f"\n{ADMIN_SCOPE_TEXT[result.usage.scope]}"
    return text + f"\nزمان بررسی: {time_text(result.checked_at, tz)}"


async def _show_report(
    message: Message, state: FSMContext, flow: BatchFlow, tz: ZoneInfo, *, notice: str = "",
) -> None:
    assert flow.report is not None
    flow.view = "report"
    report = flow.report
    failed = sum(item.total_bytes is None for item in report.results)
    complete = sum(item.complete for item in report.results)
    partial = len(report.results) - failed - complete
    lines = [f"📊 گزارش مجموع حجم مصرفی\nزمان گزارش • {time_text(report.generated_at, tz)}"]
    total = report.total_bytes
    incomplete = failed or partial
    if total is None:
        lines.append("مجموع مصرف در دسترس نیست.")
    else:
        label = "مجموع مصرف پنل‌های دارای اطلاعات معتبر" if incomplete else "مجموع مصرف"
        lines.append(f"{label}: {format_bytes(total)}")
    if incomplete:
        lines.append("⚠️ گزارش ناقص است.")
    lines.append(
        f"پنل‌های انتخاب‌شده: {len(report.results)}\n"
        f"کامل {complete} • ناقص {partial} • ناموفق {failed}"
    )
    lines.append("آغاز دورهٔ شمارنده‌ها مشخص نیست و دوره‌ها ممکن است متفاوت باشند. ترافیک مشترک میان منابع یا پنل‌ها ممکن است چند بار شمرده شود.")
    if notice:
        lines.append(notice)
    flow.report_page = source_page_index(flow.report_page, len(report.results))
    span = source_page_slice(flow.report_page)
    lines.append(details_heading("نتیجهٔ پنل‌ها", flow.report_page, len(report.results)))
    rows = []
    for index, result in enumerate(report.results[span], start=span.start):
        lines.append(_result_header(result, tz))
        row = [flow.button(f"📋 {source_label(result.selection.panel.name)}", "detail", index)]
        if result.needs_code:
            row.append(flow.button("🔐 ورود کد", "request_code", index))
        rows.append(row)
    navigation = page_buttons(flow.button, "report_page", flow.report_page, len(report.results))
    if navigation:
        rows.append(navigation)
    if report.retryable:
        rows.append([flow.button("تلاش دوباره برای موارد ناموفق یا ناقص", "retry")])
    rows.extend([
        [flow.button("🔄 به‌روزرسانی گزارش", "refresh"), flow.button("💰 محاسبه هزینه", "cost")],
        [flow.button("↩️ بازگشت به انتخاب پنل‌ها", "panels"), action("🏠 منوی اصلی", "home")],
    ])
    await _show(message, state, flow, "\n\n".join(lines), *rows)


async def _show_detail(
    message: Message, state: FSMContext, flow: BatchFlow, tz: ZoneInfo,
) -> None:
    assert flow.report is not None
    flow.view = "detail"
    result = flow.report.results[flow.detail_index]
    lines = ["📊 جزئیات مصرف پنل", _result_header(result, tz)]
    entries = []
    if isinstance(result.usage, OutboundReport):
        lines.append("منبع: شمارنده‌های تجمعی Outbound ثنایی")
        entries = [
            f"{report_section(source_label(sample.tag))}\n"
            f"آپلود: {format_bytes(sample.upload_bytes)}\n"
            f"دانلود: {format_bytes(sample.download_bytes)}\n"
            f"مصرف کل: {format_bytes(sample.total_bytes)}\n"
            f"زمان دریافت: {time_text(sample.retrieved_at, tz)}"
            for sample in result.usage.samples
        ] + [f"{source_label(tag)}\nآمار در دسترس نیست." for tag in sorted(result.usage.missing)]
    elif isinstance(result.usage, AdminUsage):
        lines.append("منبع: مصرف جاری ادمین‌های پاسارگارد")
        entries = [
            f"{report_section(source_label(sample.admin.username))}\nمصرف جاری: "
            + (format_bytes(sample.used_bytes) if sample.used_bytes is not None else "در دسترس نیست")
            + f"\nزمان دریافت: {time_text(sample.retrieved_at, tz)}"
            for sample in result.usage.samples
        ] + [f"شناسهٔ {admin_id}\nادمین قابل مشاهده نیست." for admin_id in sorted(result.usage.missing)]
    flow.detail_page = source_page_index(flow.detail_page, len(entries))
    if entries:
        lines.append(details_heading("منابع مصرف", flow.detail_page, len(entries)))
        lines.extend(entries[source_page_slice(flow.detail_page)])
    rows = []
    navigation = page_buttons(flow.button, "detail_page", flow.detail_page, len(entries))
    if navigation:
        rows.append(navigation)
    if result.needs_code:
        rows.append([flow.button("🔐 ورود کد", "request_code", flow.detail_index)])
    rows.append([flow.button("↩️ گزارش مجموع", "back_report")])
    await _show(message, state, flow, "\n\n".join(lines), *rows)


async def _open_cost(
    message: Message, state: FSMContext, flow: BatchFlow, manager: PanelManager,
) -> None:
    assert flow.report is not None
    readings = tuple(
        PanelConsumption(
            item.selection.panel, item.total_bytes, item.complete, item.error, traffic_counters(item.usage),
            admin_names=(
                {str(sample.admin.id): source_label(sample.admin.username) for sample in item.usage.samples}
                if isinstance(item.usage, AdminUsage) else None
            ),
        )
        for item in flow.report.results
    )
    flow.view = "report"
    flow.open_cost_on_report = False
    await state.set_data({"batch_flow": flow})
    await start_cost_report(
        message, state, manager, PricingInput(readings, flow.report.generated_at, flow.tag_id, flow.tag_name), flow,
        flow.button("↩️ بازگشت به گزارش مصرف", "back_report"),
    )


async def _collect(
    message: Message, state: FSMContext, flow: BatchFlow, service: MultiPanelTrafficService,
    tz: ZoneInfo, *, retry: bool = False, panel_id: int | None = None,
    code: SecretStr | None = None,
) -> None:
    flow.screen = await render(message, "در حال دریافت حجم مصرفی پنل‌ها…", screen=flow.screen)
    if flow.tag_id is not None:
        manager = service.traffic.panels
        current = await PanelTags(manager.sessions).members(flow.tag_id)
        current_revisions = [(panel.id, panel.created_at, panel.updated_at, sources) for panel, sources in current]
        previous_revisions = [
            (panel.id, panel.created_at, panel.updated_at, flow.tag_sources[panel.id]) for panel in flow.chosen
        ]
        if current_revisions != previous_revisions:
            await start_tag_cost(message, state, manager, flow.tag_id)
            return
    if retry and flow.report is not None:
        flow.report = await service.retry(flow.report, panel_id=panel_id, code=code)
    else:
        selections = [
            TrafficSelection(panel, flow.tag_sources.get(panel.id) or flow.choices[panel.id]) for panel in flow.chosen
        ]
        flow.report = await service.collect(selections)
    if flow.open_cost_on_report:
        await _open_cost(message, state, flow, service.traffic.panels)
    else:
        await _show_report(message, state, flow, tz)


async def _handle_panel_selection(
    message: Message, state: FSMContext, flow: BatchFlow, command: str, item: int,
) -> None:
    if command == "panel" and 0 <= item < len(flow.panels):
        flow.selected ^= frozenset({flow.panels[item].id})
    elif command == "panel_page":
        flow.panel_page = item
    elif command == "all":
        flow.selected = frozenset(panel.id for panel in flow.panels)
    elif command == "clear":
        flow.selected = frozenset()
    elif command == "setup":
        if not flow.selected:
            await _show_panels(message, state, flow, notice="دست‌کم یک پنل انتخاب کنید.")
        else:
            flow.setup_index = 0
            await _show_setup(message, state, flow)
        return
    else:
        return
    await _show_panels(message, state, flow)


async def _handle_setup(
    message: Message, state: FSMContext, flow: BatchFlow, service: TrafficService, command: str, item: int,
) -> None:
    if command == "previous":
        if flow.view != "confirm":
            flow.setup_index = max(0, flow.setup_index - 1)
        await _show_setup(message, state, flow)
    elif command == "back_setup":
        await _show_setup(message, state, flow)
    elif command == "catalog" and flow.view in {"setup", "catalog_error"} and flow.tag_sources.get(flow.current.id) is None:
        await _load_catalog(message, state, flow, service)
    elif command == "default" and flow.view in {"setup", "sources", "catalog_error"}:
        flow.choices[flow.current.id] = flow.tag_sources.get(flow.current.id)
        await _advance(message, state, flow)
    elif command == "keep" and flow.view == "setup" and flow.current.id in flow.choices:
        await _advance(message, state, flow)
    elif command == "defaults_all" and flow.view == "setup":
        flow.choices.update({panel_id: flow.tag_sources.get(panel_id) for panel_id in flow.selected})
        flow.setup_index = len(flow.chosen) - 1
        await _show_confirmation(message, state, flow)
    elif flow.view == "sources":
        if command == "source_confirm":
            if flow.sources:
                flow.choices[flow.current.id] = flow.sources
                await _advance(message, state, flow)
            else:
                await _show_sources(message, state, flow, notice="دست‌کم یک منبع انتخاب کنید.")
            return
        if command == "source" and 0 <= item < len(flow.catalog):
            flow.sources ^= frozenset({flow.catalog[item][0]})
        elif command == "source_page":
            flow.source_page = item
        elif command == "source_all" and flow.current.panel_type == "pasarguard":
            flow.sources = frozenset(identifier for identifier, _ in flow.catalog)
        elif command == "source_clear":
            flow.sources = frozenset()
        else:
            return
        await _show_sources(message, state, flow)


async def _handle_report(
    message: Message, state: FSMContext, flow: BatchFlow, service: MultiPanelTrafficService,
    tz: ZoneInfo, command: str, item: int,
) -> None:
    assert flow.report is not None
    if command == "refresh" and flow.view == "report":
        await _collect(message, state, flow, service, tz)
        return
    if command == "retry" and flow.view == "report":
        await _collect(message, state, flow, service, tz, retry=True)
        return
    if command == "request_code" and 0 <= item < len(flow.report.results):
        result = flow.report.results[item]
        if result.needs_code:
            flow.view = "code_report"
            flow.code_panel = result.selection.panel.id
            await _show(
                message, state, flow, f"کد شش‌رقمی فعلی «{result.selection.panel.name}» را ارسال کنید.",
                [flow.button("↩️ گزارش مجموع", "back_report")],
            )
        return
    if command == "detail" and 0 <= item < len(flow.report.results):
        flow.detail_index, flow.detail_page = item, 0
        await _show_detail(message, state, flow, tz)
        return
    if command == "back_report":
        await _show_report(message, state, flow, tz)
        return
    if command == "cost" and flow.view == "report":
        await _open_cost(message, state, flow, service.traffic.panels)
        return
    if command == "report_page" and flow.view == "report":
        flow.report_page = item
    elif command == "detail_page" and flow.view == "detail":
        flow.detail_page = item
    else:
        return
    if flow.view == "detail":
        await _show_detail(message, state, flow, tz)
    else:
        await _show_report(message, state, flow, tz)


def make_multi_panel_router(*, timezone: ZoneInfo) -> Router:
    router = Router(name="multi-panel-traffic")

    @router.callback_query(BatchAction.filter())
    async def batch_callback(
        callback: CallbackQuery, callback_data: BatchAction, state: FSMContext, panel_manager: PanelManager,
    ) -> None:
        flow = (await state.get_data()).get("batch_flow")
        if not isinstance(flow, BatchFlow) or callback_data.nonce != flow.nonce:
            await callback.answer("این گزارش دیگر فعال نیست.", show_alert=True)
            return
        message = await answer_callback(callback)
        if message.message_id != flow.screen:
            return
        flow.nonce = secrets.token_hex(5)
        command, item = callback_data.action, callback_data.item
        traffic = TrafficService(panel_manager)
        service = MultiPanelTrafficService(traffic)
        if command == "panels" and flow.tag_id is None:
            await _show_panels(message, state, flow)
        elif flow.view == "panels":
            await _handle_panel_selection(message, state, flow, command, item)
        elif flow.view == "confirm" and command == "run":
            await _collect(message, state, flow, service, timezone)
        elif flow.view in {"report", "detail", "code_report"}:
            await _handle_report(message, state, flow, service, timezone, command, item)
        else:
            await _handle_setup(message, state, flow, traffic, command, item)

    @router.message(BatchState.code)
    async def batch_code(message: Message, state: FSMContext, panel_manager: PanelManager) -> None:
        flow = (await state.get_data()).get("batch_flow")
        if not isinstance(flow, BatchFlow):
            return
        await delete_secret_message(message)
        flow.nonce = secrets.token_hex(5)
        code = (message.text or "").strip().translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
        if len(code) != 6 or not code.isascii() or not code.isdecimal():
            back = "back_setup" if flow.view == "code_catalog" else "back_report"
            await _show(message, state, flow, "کد باید شش رقم داشته باشد.", [flow.button("↩️ بازگشت", back)])
            return
        traffic = TrafficService(panel_manager)
        if flow.view == "code_catalog":
            await _load_catalog(message, state, flow, traffic, code=SecretStr(code))
        elif flow.view == "code_report":
            await _collect(message, state, flow, MultiPanelTrafficService(traffic), timezone,
                           retry=True, panel_id=flow.code_panel, code=SecretStr(code))

    return router
