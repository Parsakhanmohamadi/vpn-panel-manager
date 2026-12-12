from aiogram import Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import CallbackQuery, Message

from app.keyboards.payment_checklist import ChecklistAction
from app.services.accounting_calendar import accounting_time
from app.services.group_reports import GroupReports, GroupSetupError
from app.services.report_layout import report_entities


def make_checklist_router() -> Router:
    router = Router(name="payment-checklist")

    @router.callback_query(ChecklistAction.filter())
    async def confirm(
        callback: CallbackQuery, callback_data: ChecklistAction, group_reports: GroupReports,
    ) -> None:
        message = callback.message
        if (not 1 <= callback_data.entry < 2**63 or not isinstance(message, Message)
                or message.from_user is None or message.from_user.id != callback.bot.id):
            await callback.answer("این دکمه معتبر نیست.", show_alert=True)
            return
        try:
            entry = await group_reports.confirm_checklist(
                callback.bot, message.chat.id, message.message_thread_id, message.message_id,
                callback_data.entry, callback.from_user.id,
            )
        except GroupSetupError as exc:
            await callback.answer(str(exc), show_alert=True)
            return
        except TelegramAPIError:
            await callback.answer("بررسی عضویت ممکن نشد. دوباره تلاش کنید.", show_alert=True)
            return
        assert entry.paid_at is not None
        try:
            text = f"{entry.body}\n\n✅ پرداخت شد\nزمان ثبت • {accounting_time(entry.paid_at)} تهران"
            await message.edit_text(text, reply_markup=None, entities=report_entities(text))
        except TelegramBadRequest as exc:
            if "message is not modified" not in exc.message.lower():
                await callback.answer("پرداخت ثبت شد. برای تازه کردن پیام دوباره دکمه را بزنید.", show_alert=True)
                return
        except TelegramAPIError:
            await callback.answer("پرداخت ثبت شد. برای تازه کردن پیام دوباره دکمه را بزنید.", show_alert=True)
            return
        await callback.answer("پرداخت ثبت شده است.")

    return router
