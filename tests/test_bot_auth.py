import asyncio
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.fsm.context import FSMContext
from aiogram.methods import SendMessage
from aiogram.types import CallbackQuery, Message, Update, User

from app.bot import create_dispatcher

BOT_TOKEN = "123456:example-token-for-tests"


def telegram_user(user_id: int) -> dict:
    return {"id": user_id, "first_name": "Test", "username": "same_name", "is_bot": False}


def telegram_message(user_id: int, chat_type: str = "private", text: str = "/start") -> dict:
    return {
        "message_id": 1,
        "date": 1700000000,
        "chat": {"id": user_id if chat_type == "private" else -100, "type": chat_type},
        "from": telegram_user(user_id),
        "text": text,
    }


@pytest.mark.asyncio
async def test_dispatcher_rejects_unauthorized_and_nonprivate_updates(monkeypatch):
    dispatcher = create_dispatcher(frozenset({101}))
    responses = []
    middleware_state_keys = []

    @dispatcher.callback_query()
    async def on_callback(callback: CallbackQuery, state: FSMContext) -> None:
        responses.append(callback.from_user.id)
        middleware_state_keys.append(state.key)

    allowed_callback = {
        "id": "test",
        "from": telegram_user(101),
        "chat_instance": "chat",
        "message": telegram_message(101),
        "data": "test-action",
    }

    async with Bot(BOT_TOKEN) as bot:
        monkeypatch.setattr(bot, "me", AsyncMock(return_value=User(id=bot.id, first_name="Bot", is_bot=True)))
        send = AsyncMock()
        monkeypatch.setattr(bot.session, "make_request", send)

        blocked = [
            {"message": telegram_message(202)},
            {"message": telegram_message(101, "supergroup")},
            {"message": {**telegram_message(101), "from": telegram_user(202)}},
            {"callback_query": {**allowed_callback, "from": telegram_user(202)}},
            {"callback_query": {**allowed_callback, "message": telegram_message(101, "group")}},
            {"callback_query": {**allowed_callback, "message": telegram_message(202)}},
            {"callback_query": {**allowed_callback, "message": None, "inline_message_id": "inline"}},
            {"inline_query": {"id": "inline", "from": telegram_user(101), "query": "", "offset": ""}},
            {"edited_message": telegram_message(101)},
        ]
        for number, payload in enumerate(blocked, start=1):
            update = Update.model_validate({"update_id": number, **payload})
            await dispatcher.feed_update(bot, update)

        send.assert_not_awaited()
        assert responses == []

        await dispatcher.feed_update(
            bot,
            Update.model_validate({"update_id": 20, "message": telegram_message(101)}),
        )
        send.assert_awaited_once()
        method = send.await_args.args[1]
        assert isinstance(method, SendMessage)
        assert method.chat_id == 101
        assert method.text == "دسترسی شما به ربات تأیید شد."

        await dispatcher.feed_update(
            bot, Update.model_validate({"update_id": 21, "callback_query": allowed_callback})
        )
        assert responses == [101]
        assert middleware_state_keys[0].user_id == 101


@pytest.mark.asyncio
async def test_each_telegram_admin_has_separate_fsm_state():
    dispatcher = create_dispatcher(frozenset({101, 202}))
    seen = {}

    @dispatcher.message()
    async def select(message: Message, state: FSMContext) -> None:
        assert message.from_user is not None
        if message.text == "read":
            seen[message.from_user.id] = (await state.get_state(), await state.get_data())
        else:
            await state.set_state(f"selected:{message.text}")
            await state.update_data(panel=message.text)

    async with Bot(BOT_TOKEN) as bot:
        async def feed(number: int, user_id: int, text: str) -> None:
            payload = {"update_id": number, "message": telegram_message(user_id, text=text)}
            await dispatcher.feed_update(bot, Update.model_validate(payload))

        await asyncio.gather(feed(1, 101, "first"), feed(2, 202, "second"))
        await asyncio.gather(feed(3, 202, "read"), feed(4, 101, "read"))

    assert seen == {
        101: ("selected:first", {"panel": "first"}),
        202: ("selected:second", {"panel": "second"}),
    }
