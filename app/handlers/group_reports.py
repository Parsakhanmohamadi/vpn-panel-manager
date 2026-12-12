import re

from aiogram import Router
from aiogram.exceptions import TelegramAPIError
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from app.handlers.panel_ui import answer_callback, render
from app.keyboards.panels import GroupAction, action, group_button, menu
from app.services.group_reports import GroupReports, GroupSetupError


class GroupState(StatesGroup):
    chat_id = State()


async def show_group(message: Message, group_reports: GroupReports, *, notice: str = "") -> None:
    group = await group_reports.active_group()
    text = "اتصال به گروه تلگرامی"
    if group is None:
        text += "\n\nگروهی برای دریافت گزارش‌ها متصل نیست."
        button = group_button("اتصال گروه", "setup")
    else:
        hours = await group_reports.hourly_report_hours()
        text += (
            f"\nشناسهٔ گروه: {group.chat_id}\n\n"
            f"• گزارش ساعتی: هر {hours} ساعت\n"
            "• گزارش روزانه و مالی: نیمه‌شب تهران\n"
            "• چک‌لیست پرداخت: موعد ریست اتوماتیک هر تگ"
        )
        button = group_button("قطع اتصال", "disconnect", group.chat_id)
    if notice:
        text += f"\n\n{notice}"
    await render(message, text, menu([button], [action("↩️ منوی اصلی", "home")]), screen=message.message_id)


def make_group_router() -> Router:
    router = Router(name="telegram-group-reports")

    @router.callback_query(GroupAction.filter())
    async def group_action(
        callback: CallbackQuery, callback_data: GroupAction, state: FSMContext, group_reports: GroupReports,
    ) -> None:
        message = await answer_callback(callback)
        await state.clear()
        if callback_data.action == "setup":
            await render(
                message,
                "اتصال به گروه تلگرامی\n\n"
                "۱. تاپیک‌ها را در سوپرگروه فعال کن.\n"
                "۲. ربات را مدیر گروه کن و مجوز مدیریت تاپیک‌ها را بده.\n"
                "۳. با حساب مدیر گروه، شناسهٔ عددی گروه با پیشوند ‎-100 را بفرست.",
                menu([group_button("↩️ بازگشت", "open")]), screen=message.message_id,
            )
            await state.set_state(GroupState.chat_id)
        elif callback_data.action == "disconnect":
            await render(
                message, f"ارسال گزارش به گروه {callback_data.chat_id} قطع شود؟",
                menu([group_button("تأیید قطع اتصال", "confirm_disconnect", callback_data.chat_id)],
                     [group_button("↩️ بازگشت", "open")]), screen=message.message_id,
            )
        elif callback_data.action == "confirm_disconnect":
            disconnected = await group_reports.disconnect(message.bot, callback_data.chat_id, callback.from_user.id)
            notice = "اتصال گروه قطع شد." if disconnected else "گروه متصل تغییر کرده است."
            await show_group(message, group_reports, notice=notice)
        else:
            await show_group(message, group_reports)

    @router.message(GroupState.chat_id)
    async def receive_chat_id(message: Message, state: FSMContext, group_reports: GroupReports) -> None:
        value = (message.text or "").strip().translate(str.maketrans(
            "۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789",
        ))
        if not re.fullmatch(r"-100[0-9]{1,15}", value) or int(value) <= -(2**52):
            await message.answer("شناسهٔ عددی سوپرگروه را با پیشوند ‎-100 بفرست.")
            return
        try:
            await group_reports.connect(message.bot, int(value), message.from_user.id)
        except GroupSetupError as exc:
            await message.answer(str(exc))
            return
        except TelegramAPIError:
            await group_reports.error("تلگرام هنگام اتصال گروه یا ساخت تاپیک خطا داد.")
            await message.answer("اتصال گروه یا ساخت تاپیک ناموفق بود. شناسه و مجوزهای گروه را بررسی و دوباره ارسال کن.")
            return
        await state.clear()
        await message.answer(
            "گروه متصل شد و تاپیک‌های گزارش و چک‌لیست پرداخت آماده‌اند.",
            reply_markup=menu([group_button("اتصال به گروه تلگرامی", "open")]),
        )

    return router
