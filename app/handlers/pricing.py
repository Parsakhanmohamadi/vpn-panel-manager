import secrets
from dataclasses import dataclass, field
from typing import Protocol
from zoneinfo import ZoneInfo

from aiogram import Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, Message

from app.handlers.panel_ui import answer_callback, render, time_text
from app.handlers.traffic_ui import details_heading, page_buttons, source_page_index, source_page_slice
from app.keyboards.panels import action, menu
from app.services.report_layout import report_label, report_section
from app.services.group_reports import GroupReports, GroupSetupError
from app.services.panel_manager import PanelChanged, PanelManager
from app.services.payments import PaymentError, PaymentService
from app.services.pricing import (
    TARIFF_NAMES, CostLine, PricingInput, PricingService, RatedPanel, TariffCosts, TariffProfile,
    active_tariff_numbers, format_tomans, parse_tariff_price, price_report,
)
from app.services.traffic_service import format_bytes


class CostAction(CallbackData, prefix="pc"):
    nonce: str
    action: str
    item: int = 0


class TariffAction(CallbackData, prefix="pt"):
    nonce: str
    action: str
    item: int = 0


class TariffState(StatesGroup):
    editing = State()


class ReportScreen(Protocol):
    screen: int


@dataclass
class CostFlow:
    pricing_input: PricingInput
    panels: tuple[RatedPanel, ...]
    parent: ReportScreen
    back: InlineKeyboardButton
    nonce: str = field(default_factory=lambda: secrets.token_hex(5))
    results: tuple[TariffCosts, ...] = ()
    page: int = 0

    def button(self, text: str, operation: str, item: int = 0) -> InlineKeyboardButton:
        return InlineKeyboardButton(
            text=text, callback_data=CostAction(nonce=self.nonce, action=operation, item=item).pack(),
        )


@dataclass
class TariffFlow:
    profile: TariffProfile
    screen: int
    nonce: str = field(default_factory=lambda: secrets.token_hex(5))
    slot: int = 0
    editing: str = ""

    def button(self, text: str, operation: str, item: int = 0) -> InlineKeyboardButton:
        return InlineKeyboardButton(
            text=text, callback_data=TariffAction(nonce=self.nonce, action=operation, item=item).pack(),
        )


async def _show_cost(
    message: Message, state: FSMContext, flow: CostFlow, text: str, *rows: list[InlineKeyboardButton],
) -> None:
    flow.parent.screen = await render(
        message, text, menu(*rows, [flow.back, action("🏠 منوی اصلی", "home")]), screen=flow.parent.screen,
    )
    await state.update_data(cost_flow=flow)


async def _show_rate_menu(
    message: Message, state: FSMContext, flow: CostFlow,
) -> None:
    flow.results = ()
    rows = []
    basis = "GB"
    numbers = active_tariff_numbers(flow.panels)
    for number in numbers:
        label = TARIFF_NAMES[number - 1]
        if len(flow.panels) == 1:
            rate = next(rate for rate in flow.panels[0].rates if rate.number == number)
            assert rate.price is not None
            label = f"{rate.name} | {rate.price:,} تومان / {basis}"
        rows.append([flow.button(label, "quote", number)])
    if numbers:
        rows.append([flow.button("همهٔ تعرفه‌های فعال", "quote")])
    text = f"💰 محاسبهٔ هزینه\nمبنای تعرفه: تومان به‌ازای {basis}"
    if not numbers:
        stale = any(panel.rates_unavailable for panel in flow.panels)
        text += ("\nپنل یا مقصد اتصال آن تغییر کرده است. گزارش تازه بگیرید." if stale
                 else "\nبرای پنل‌های این گزارش تعرفهٔ فعالی ثبت نشده است.")
    await _show_cost(message, state, flow, text, *rows)


async def start_cost_report(
    message: Message, state: FSMContext, manager: PanelManager, pricing_input: PricingInput,
    parent: ReportScreen, back: InlineKeyboardButton,
) -> None:
    flow = CostFlow(pricing_input, await PricingService(manager).rates_for(pricing_input.readings), parent, back)
    await _show_rate_menu(message, state, flow)


def _cost_line(line: CostLine, basis: str) -> str:
    reading = line.reading
    text = report_section(report_label(reading.panel.name))
    if reading.used_bytes is not None:
        usage_label = "مصرف" if reading.complete else "مصرف دارای آمار"
        text += f"\n{usage_label}: {format_bytes(reading.used_bytes)}"
    if line.tariff is not None and line.tariff.price is not None:
        text += f"\n{report_label(line.tariff.name)}: {line.tariff.price:,} تومان / {basis}"
    if line.amount is None:
        text += f"\nهزینه محاسبه نشد. {line.reason or ''}"
    else:
        label = "هزینه" if reading.complete else "هزینهٔ بخش دارای آمار"
        text += f"\n{label}: {format_tomans(line.amount)}"
    return text


async def _show_quotes(
    message: Message, state: FSMContext, flow: CostFlow, timezone: ZoneInfo,
) -> None:
    basis = "GB"
    lines = [
        f"💰 گزارش هزینهٔ مصرف\nزمان گزارش • {time_text(flow.pricing_input.measured_at, timezone)}",
        f"تعرفه‌ها بر حسب تومان به‌ازای {basis} هستند.",
    ]
    if flow.pricing_input.tag_name:
        lines[0] += f"\nتگ • {report_label(flow.pricing_input.tag_name)}"
    volumes = [reading.used_bytes for reading in flow.pricing_input.readings if reading.used_bytes is not None]
    if volumes:
        incomplete = any(not reading.complete for reading in flow.pricing_input.readings)
        label = "مجموع مصرف دارای آمار" if incomplete else "مجموع مصرف"
        lines.append(f"{label}: {format_bytes(sum(volumes))}")
    if len(flow.panels) > 1:
        lines.append("دورهٔ شمارنده‌ها ممکن است متفاوت باشد و ترافیک مشترک ممکن است چند بار ثبت شده باشد.")
    if any(result.incomplete for result in flow.results):
        lines.append("⚠️ گزارش هزینه ناقص است.")
    entries = []
    totals = [report_section("جمع هزینه بر اساس تعرفه")]
    for result in flow.results:
        label = TARIFF_NAMES[result.number - 1]
        if len(result.lines) == 1 and result.lines[0].tariff is not None:
            label = result.lines[0].tariff.name
        total = result.total
        if total is None:
            totals.append(f"{label}: مجموع هزینه در دسترس نیست.")
        else:
            title = "مجموع ناقص" if result.incomplete else "مجموع هزینه"
            totals.append(f"{title} {label}: {format_tomans(total)}")
        for line in result.lines:
            entries.append(f"{_cost_line(line, basis)}\nشمارهٔ تعرفه: {result.number}")
    flow.page = source_page_index(flow.page, len(entries))
    lines.append("\n".join(totals))
    if entries:
        lines.append(details_heading("جزئیات پنل‌ها", flow.page, len(entries)))
        lines.extend(entries[source_page_slice(flow.page)])
    rows = []
    navigation = page_buttons(flow.button, "page", flow.page, len(entries))
    if navigation:
        rows.append(navigation)
    for result in flow.results:
        if result.total is not None and not result.incomplete and all(line.reading.counters for line in result.lines):
            rows.append([flow.button(f"ارسال پیش‌فاکتور تعرفهٔ {result.number} به پرداختی‌ها", "payment", result.number)])
    rows.append([flow.button("↩️ انتخاب تعرفه", "rates")])
    await _show_cost(message, state, flow, "\n\n".join(lines), *rows)


async def _show_tariffs(
    message: Message, state: FSMContext, flow: TariffFlow, *, notice: str = "",
) -> None:
    flow.editing = ""
    flow.nonce = secrets.token_hex(5)
    basis = "GB"
    lines = [f"🏷 تعرفه‌های پنل\nپنل • {report_label(flow.profile.panel.name)}", f"مبنای تعرفه: تومان به‌ازای {basis}"]
    rows = []
    for rate in flow.profile.tariffs:
        price = f"{rate.price:,} تومان / {basis}" if rate.price is not None else "غیرفعال"
        lines.append(f"{report_section(f'تعرفهٔ {rate.number} · {report_label(rate.name)}')}\n{price}")
        rows.append([flow.button(f"نام تعرفه {rate.number}", "name", rate.number),
                     flow.button(f"قیمت تعرفه {rate.number}", "price", rate.number)])
    if notice:
        lines.append(notice)
    rows.append([action("↩️ جزئیات پنل", "detail", flow.profile.panel.id)])
    flow.screen = await render(message, "\n\n".join(lines), menu(*rows), screen=flow.screen)
    await state.set_state(None)
    await state.set_data({"tariff_flow": flow})


async def start_tariff_settings(
    message: Message, state: FSMContext, manager: PanelManager, panel_id: int,
) -> None:
    profile = await PricingService(manager).profile(panel_id)
    await _show_tariffs(message, state, TariffFlow(profile, message.message_id))


async def _prompt_tariff(
    message: Message, state: FSMContext, flow: TariffFlow, *, notice: str = "",
) -> None:
    if flow.editing == "name":
        text = f"نام نمایشی تازهٔ تعرفه {flow.slot} را وارد کنید."
    else:
        basis = "GB"
        text = f"قیمت تعرفه {flow.slot} را به تومان به‌ازای {basis} وارد کنید. صفر تعرفه را غیرفعال می‌کند."
    if notice:
        text = f"{notice}\n\n{text}"
    flow.screen = await render(
        message, text, menu([flow.button("✖️ لغو تغییر", "cancel")]), screen=flow.screen,
    )
    await state.set_state(TariffState.editing)
    await state.set_data({"tariff_flow": flow})


def make_pricing_router(*, timezone: ZoneInfo) -> Router:
    router = Router(name="pricing")

    @router.callback_query(CostAction.filter())
    async def cost_callback(
        callback: CallbackQuery, callback_data: CostAction, state: FSMContext, panel_manager: PanelManager,
        payments: PaymentService,
    ) -> None:
        flow = (await state.get_data()).get("cost_flow")
        if not isinstance(flow, CostFlow) or callback_data.nonce != flow.nonce:
            await callback.answer("این گزارش هزینه دیگر فعال نیست.", show_alert=True)
            return
        message = await answer_callback(callback)
        if message.message_id != flow.parent.screen:
            return

        operation, item = callback_data.action, callback_data.item
        if operation in {"quote", "rates"}:
            flow.panels = await PricingService(panel_manager).rates_for(flow.pricing_input.readings)
            numbers = active_tariff_numbers(flow.panels)
            if operation == "rates" or not numbers or (item and item not in numbers):
                await _show_rate_menu(message, state, flow)
                return
            flow.results = tuple(price_report(flow.panels, number) for number in ((item,) if item else numbers))
            flow.page = 0
        elif operation == "payment":
            quote = next((result for result in flow.results if result.number == item), None)
            if quote is not None:
                try:
                    payment_id = await payments.publish(message.bot, callback.from_user.id, flow.pricing_input, quote)
                except (PaymentError, GroupSetupError) as exc:
                    await message.answer(str(exc))
                except TelegramAPIError:
                    await message.answer("ارسال پیش‌فاکتور به گروه ممکن نشد.")
                else:
                    await message.answer(f"پیش‌فاکتور {payment_id} به تاپیک پرداختی‌ها فرستاده شد.")
            return
        elif operation == "page" and flow.results:
            flow.page = item
        else:
            return
        await _show_quotes(message, state, flow, timezone)

    @router.callback_query(TariffAction.filter())
    async def tariff_callback(callback: CallbackQuery, callback_data: TariffAction, state: FSMContext) -> None:
        flow = (await state.get_data()).get("tariff_flow")
        if not isinstance(flow, TariffFlow) or callback_data.nonce != flow.nonce:
            await callback.answer("این منوی تعرفه دیگر فعال نیست.", show_alert=True)
            return
        message = await answer_callback(callback)
        if message.message_id != flow.screen:
            return
        if callback_data.action == "cancel":
            await _show_tariffs(message, state, flow)
        elif callback_data.action in {"name", "price"} and callback_data.item in (1, 2, 3):
            flow.slot, flow.editing = callback_data.item, callback_data.action
            flow.nonce = secrets.token_hex(5)
            await _prompt_tariff(message, state, flow)

    @router.message(TariffState.editing)
    async def tariff_message(
        message: Message, state: FSMContext, panel_manager: PanelManager, group_reports: GroupReports,
    ) -> None:
        flow = (await state.get_data()).get("tariff_flow")
        if not isinstance(flow, TariffFlow):
            return
        if message.text is None:
            await _prompt_tariff(message, state, flow, notice="مقدار را به‌صورت متن ارسال کنید.")
            return
        pricing = PricingService(panel_manager)
        try:
            if flow.editing == "name":
                flow.profile = await pricing.edit(flow.profile.panel, flow.slot, name=message.text)
            else:
                flow.profile = await pricing.edit(flow.profile.panel, flow.slot, price=parse_tariff_price(message.text))
        except ValueError as exc:
            await _prompt_tariff(message, state, flow, notice=str(exc))
            return
        except PanelChanged:
            await state.clear()
            await render(
                message, "پنل تغییر کرده است. تعرفه‌ها را دوباره از جزئیات پنل باز کنید.",
                menu([action("↩️ مدیریت پنل‌ها", "list")]), screen=flow.screen,
            )
            return
        field = "نام" if flow.editing == "name" else "قیمت"
        await group_reports.audit(message.from_user.id, f"{field} تعرفهٔ {flow.slot} را تغییر داد", flow.profile.panel.id)
        await _show_tariffs(message, state, flow, notice="تعرفه ذخیره شد.")

    return router
