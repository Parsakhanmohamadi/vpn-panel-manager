from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.dispatcher.middlewares.user_context import EventContext
from aiogram.enums import ChatType
from aiogram.types import Message, TelegramObject, Update


class AuthMiddleware(BaseMiddleware):
    def __init__(self, authorized_user_ids: frozenset[int]) -> None:
        self.authorized_user_ids = authorized_user_ids

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        if not isinstance(event, Update):
            return None
        if event.message is None:
            callback = event.callback_query
            if callback is None or not isinstance(callback.message, Message):
                return None

        context: EventContext = data["event_context"]
        user, chat = context.user, context.chat
        if (
            user is None
            or user.is_bot
            or user.id not in self.authorized_user_ids
            or chat is None
            or chat.type != ChatType.PRIVATE
            or chat.id != user.id
            or context.sender_chat is not None
        ):
            return None

        return await handler(event, data)
