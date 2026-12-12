from contextlib import suppress
from datetime import datetime
from zoneinfo import ZoneInfo

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, LinkPreviewOptions, Message

from app.services.report_layout import report_entities

PREVIEW = LinkPreviewOptions(is_disabled=True)


async def render(
    message: Message, text: str, keyboard: InlineKeyboardMarkup | None = None, *, screen: int | None = None
) -> int:
    entities = report_entities(text) if "\n" in text else None
    typed_reply = message.from_user is not None and not message.from_user.is_bot
    if screen is not None and (not typed_reply or screen > message.message_id):
        try:
            await message.bot.edit_message_text(
                text=text, chat_id=message.chat.id, message_id=screen,
                reply_markup=keyboard, link_preview_options=PREVIEW, entities=entities,
            )
            return screen
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc):
                return screen
    sent = await message.answer(text, reply_markup=keyboard, link_preview_options=PREVIEW, entities=entities)
    if typed_reply and screen is not None and screen < message.message_id:
        with suppress(TelegramAPIError):
            await message.bot.edit_message_reply_markup(chat_id=message.chat.id, message_id=screen, reply_markup=None)
    return sent.message_id


async def answer_callback(callback: CallbackQuery) -> Message:
    await callback.answer()
    assert isinstance(callback.message, Message)
    return callback.message


async def delete_secret_message(message: Message) -> None:
    try:
        await message.delete()
    except TelegramAPIError:
        pass


def time_text(value: datetime | None, timezone: ZoneInfo) -> str:
    return value.astimezone(timezone).strftime("%Y-%m-%d %H:%M:%S %Z") if value else "—"
