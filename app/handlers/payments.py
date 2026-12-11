from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import CommandObject, CommandStart
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, Message

from app.handlers.panel_ui import answer_callback, render
from app.keyboards.panels import action, menu
from app.services.group_reports import GroupSetupError
from app.services.payments import PaymentError, PaymentService, pending


class ConfirmPayment(CallbackData, prefix="pay"):
    payment_id: str


def make_payments_router() -> Router:
    router = Router(name="payments")

    @router.message(CommandStart(deep_link=True), F.text.regexp(r"^/start(?:@\w+)? pay_[a-f0-9]{24}$"))
    async def open_payment(message: Message, command: CommandObject, state: FSMContext, payments: PaymentService) -> None:
        await state.clear()
        payment_id = command.args.removeprefix("pay_")
        payment = await payments.get(payment_id)
        if not pending(payment, message.from_user.id):
            await message.answer("این پرداخت برای حساب شما معتبر نیست یا زمان آن تمام شده است.")
            return
        assert payment is not None
        rows = payment.payload["rows"]
        text = (
            f"پرداخت {payment.id} برای {len(rows)} پنل\n\n"
            "ابتدا فایل پشتیبان پنل‌های ثنایی در تاپیک بکاپ ارسال می‌شود. سپس مبلغ طبق آخرین خواندن ثبت می‌شود "
            "و فقط خروجی‌ها و ادمین‌های انتخاب‌شده صفر می‌شوند. اعضای گروه به فایل‌های پشتیبان دسترسی دارند. "
            "این ریست مصرف قابل بازگشت نیست."
        )
        await message.answer(text, reply_markup=menu(
            [InlineKeyboardButton(text="تأیید پرداخت و ریست", callback_data=ConfirmPayment(payment_id=payment_id).pack())],
            [action("✖️ لغو", "home")],
        ))

    @router.callback_query(ConfirmPayment.filter())
    async def confirm_payment(
        callback: CallbackQuery, callback_data: ConfirmPayment, payments: PaymentService,
    ) -> None:
        message = await answer_callback(callback)
        screen = await render(message, "در حال بررسی و اجرای پرداخت…", screen=message.message_id)
        try:
            result = await payments.execute(message.bot, callback.from_user.id, callback_data.payment_id)
        except (PaymentError, GroupSetupError) as exc:
            result = str(exc)
        except TelegramAPIError:
            result = "اتصال به گروه پرداخت در تلگرام ممکن نشد."
        await render(message, result, menu([action("↩️ منوی اصلی", "home")]), screen=screen)

    return router
