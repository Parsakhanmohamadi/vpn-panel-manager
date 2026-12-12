import secrets
from dataclasses import dataclass, field

from aiogram import Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, Message

from app.handlers.panel_ui import answer_callback, render
from app.handlers.traffic_ui import page_buttons, source_page_index, source_page_slice
from app.keyboards.panels import action, menu
from app.panels.base import PanelError
from app.services.accounting_calendar import RULE_LABELS, accounting_time
from app.services.automatic_accounting import AutomaticAccounting, AutomaticAccountingError
from app.services.group_reports import GroupReports, GroupSetupError
from app.services.panel_manager import PanelChanged, PanelManager
from app.services.report_layout import report_label, report_section
from app.services.pricing import PricingService
from app.services.traffic_service import TrafficService


class AutomaticAction(CallbackData, prefix="auto"):
    command: str
    item: int = 0
    nonce: str = ""


class AutomaticState(StatesGroup):
    active = State()
    hours = State()


@dataclass
class Draft:
    screen: int
    step: str = "panel"
    nonce: str = field(default_factory=lambda: secrets.token_hex(5))
    choices: tuple[tuple[int, str], ...] = ()
    panel: int = 0
    panel_name: str = ""
    source: str = "*"
    source_name: str = "همهٔ اوت‌باندها"
    rule: str = ""
    hours: int | None = None
    tariff: int = 0

    def button(self, label: str, command: str, item: int = 0) -> InlineKeyboardButton:
        return InlineKeyboardButton(
            text=label, callback_data=AutomaticAction(command=command, item=item, nonce=self.nonce).pack(),
        )


async def _show(message: Message, state: FSMContext, draft: Draft, text: str, *rows) -> None:
    navigation = () if draft.step == "list" else ([action("↩️ محاسبه اتوماتیک", "automatic")],)
    draft.screen = await render(message, text, menu(*rows, *navigation), screen=draft.screen)
    await state.set_state(AutomaticState.hours if draft.step == "hours" else AutomaticState.active)
    await state.set_data({"automatic": draft})


async def show_automatic(
    message: Message, state: FSMContext, accounting: AutomaticAccounting, page: int = 0, *, notice: str = "",
) -> None:
    programs = await accounting.list()
    page = source_page_index(page, len(programs))
    draft = Draft(message.message_id, step="list")
    rows = []
    lines = ["محاسبه اتوماتیک", notice] if notice else ["محاسبه اتوماتیک"]
    for schedule in programs[source_page_slice(page)]:
        period = f"{schedule.hours} ساعت" if schedule.rule == "hours" else RULE_LABELS[schedule.rule]
        target = "" if schedule.source_key == "*" else f" · ادمین {schedule.source_key}"
        name = report_label(schedule.target["name"], limit=80)
        lines.append(
            f"{report_section(f'{name}{target}')}\n"
            f"بازهٔ تکرار • {period}\nموعد بعدی • {accounting_time(schedule.due_at)} تهران"
        )
        if schedule.status != "running":
            rows.append([draft.button(f"توقف برنامهٔ {schedule.id}", "pause", schedule.id)])
    if not programs:
        lines.append("برنامهٔ فعالی وجود ندارد.")
    nav = page_buttons(draft.button, "list_page", page, len(programs))
    if nav:
        rows.append(nav)
    rows.extend(([draft.button("افزودن برنامه", "add")], [action("🏠 منوی اصلی", "home")]))
    await _show(message, state, draft, "\n\n".join(lines), *rows)


async def _choices(message: Message, state: FSMContext, draft: Draft, page: int) -> None:
    page = source_page_index(page, len(draft.choices))
    rows = [
        [draft.button(label, "choose", identifier)]
        for identifier, label in draft.choices[source_page_slice(page)]
    ]
    nav = page_buttons(draft.button, "page", page, len(draft.choices))
    if nav:
        rows.append(nav)
    title = "کدام پنل را زمان‌بندی می‌کنی؟" if draft.step == "panel" else "کدام ادمین پاسارگارد را محاسبه و ریست می‌کنی؟"
    await _show(message, state, draft, title if rows else "گزینه‌ای برای انتخاب پیدا نشد.", *rows)


async def _period(message: Message, state: FSMContext, draft: Draft) -> None:
    draft.step = "period"
    labels = ("روزانه · نیمه‌شب تهران", "هفتگی · شروع شنبه", "ماهانهٔ شمسی", "تنظیم دلخواه")
    await _show(message, state, draft, "بازهٔ محاسبه را انتخاب کن.",
                *([draft.button(label, "period", index)] for index, label in enumerate(labels)))


async def _tariffs(message: Message, state: FSMContext, draft: Draft, manager: PanelManager) -> None:
    draft.step = "tariff"
    profile = await PricingService(manager).profile(draft.panel)
    rows = [
        [draft.button(f"{rate.name} · {rate.price:,} تومان / GB", "tariff", rate.number)]
        for rate in profile.tariffs if rate.price is not None
    ]
    text = "تعرفه‌ای را که این برنامه با آن حساب می‌کند انتخاب کن." if rows else "این پنل تعرفهٔ فعال ندارد."
    await _show(message, state, draft, text, *rows)


def make_automatic_router() -> Router:
    router = Router(name="automatic-accounting")

    @router.callback_query(AutomaticAction.filter())
    async def command(
        callback: CallbackQuery, callback_data: AutomaticAction, state: FSMContext, panel_manager: PanelManager,
        automatic_accounting: AutomaticAccounting, group_reports: GroupReports,
    ) -> None:
        draft = (await state.get_data()).get("automatic")
        if (not isinstance(draft, Draft) or draft.nonce != callback_data.nonce
                or callback.message.message_id != draft.screen):
            await callback.answer("این منوی زمان‌بندی دیگر فعال نیست.", show_alert=True)
            return
        message = await answer_callback(callback)
        command, item = callback_data.command, callback_data.item
        draft.nonce = secrets.token_hex(5)
        try:
            if command == "add" and draft.step == "list":
                draft.step = "panel"
                draft.choices = tuple((panel.id, panel.name[:90]) for panel in await panel_manager.list_panels())
                await _choices(message, state, draft, 0)
            elif command == "list_page" and draft.step == "list":
                await show_automatic(message, state, automatic_accounting, item)
            elif command == "pause" and draft.step == "list":
                stopped = await automatic_accounting.pause(item)
                if stopped:
                    await group_reports.audit(callback.from_user.id, f"برنامهٔ محاسبه اتوماتیک {item} را متوقف کرد")
                text = "برنامه متوقف شد." if stopped else "برنامه در حال اجراست یا قبلاً متوقف شده است."
                await show_automatic(message, state, automatic_accounting, notice=text)
            elif command == "page" and draft.step in {"panel", "admin"}:
                await _choices(message, state, draft, item)
            elif command == "choose" and draft.step == "panel" and item in dict(draft.choices):
                panel, _ = await panel_manager.panel(item)
                draft.panel, draft.panel_name = panel.id, panel.name
                if panel.panel_type == "sanaei":
                    await _period(message, state, draft)
                else:
                    catalog = await TrafficService(panel_manager).read_admins(panel)
                    draft.step = "admin"
                    draft.choices = tuple((admin.id, admin.username[:90]) for admin in catalog.directory.admins)
                    await _choices(message, state, draft, 0)
            elif command == "choose" and draft.step == "admin" and item in dict(draft.choices):
                draft.source = str(item)
                draft.source_name = dict(draft.choices)[item]
                await _period(message, state, draft)
            elif command == "period" and draft.step == "period" and 0 <= item < len(RULE_LABELS):
                draft.rule = tuple(RULE_LABELS)[item]
                if draft.rule == "hours":
                    draft.step = "hours"
                    await _show(message, state, draft, "تعداد ساعت بین ۱ تا ۱۰۰۰ را بنویس. شروع از سر ساعت کامل بعدی تهران است.")
                else:
                    await _tariffs(message, state, draft, panel_manager)
            elif command == "tariff" and draft.step == "tariff" and item in (1, 2, 3):
                draft.tariff, draft.step = item, "confirm"
                period = f"هر {draft.hours} ساعت" if draft.rule == "hours" else RULE_LABELS[draft.rule]
                await _show(message, state, draft, (
                    "تأیید برنامهٔ محاسبه اتوماتیک\n\n"
                    f"پنل: {draft.panel_name}\nمنبع: {draft.source_name}\nبازه: {period}\nتعرفه: {item}\n\n"
                    "• در موعد مقرر شمارندهٔ انتخاب‌شده صفر می‌شود.\n"
                    "• پشتیبان ثنایی پیش از ریست ارسال می‌شود.\n"
                    "• هزینهٔ دورهٔ اول از زمان ثبت نمونهٔ آغاز حساب می‌شود."
                ), [draft.button("تأیید و فعال‌سازی ریست خودکار", "activate")])
            elif command == "activate" and draft.step == "confirm":
                schedule = await automatic_accounting.create(
                    message.bot, callback.from_user.id, draft.panel, draft.source, draft.rule, draft.hours, draft.tariff,
                )
                await group_reports.audit(callback.from_user.id, f"برنامهٔ محاسبه اتوماتیک {schedule.id} را ساخت", draft.panel)
                await show_automatic(message, state, automatic_accounting, notice="برنامه فعال شد.")
        except (AutomaticAccountingError, GroupSetupError) as exc:
            await show_automatic(message, state, automatic_accounting, notice=str(exc))
        except (TelegramAPIError, PanelError, PanelChanged):
            await show_automatic(message, state, automatic_accounting, notice="دسترسی به پنل یا گروه ممکن نشد.")

    @router.message(AutomaticState.hours)
    async def receive_hours(message: Message, state: FSMContext, panel_manager: PanelManager) -> None:
        draft = (await state.get_data()).get("automatic")
        if not isinstance(draft, Draft):
            return
        digits = (message.text or "").strip().translate(str.maketrans(
            "۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789",
        ))
        if not digits.isascii() or not digits.isdecimal() or len(digits) > 4 or not 1 <= int(digits) <= 1000:
            await _show(message, state, draft, "لطفاً یک عدد صحیح از ۱ تا ۱۰۰۰ وارد کن.")
            return
        draft.hours = int(digits)
        await _tariffs(message, state, draft, panel_manager)

    return router
