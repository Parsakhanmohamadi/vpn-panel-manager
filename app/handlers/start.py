from aiogram import Router
from aiogram.filters import CommandStart
from aiogram.types import Message


def make_start_router() -> Router:
    router = Router(name="start")

    @router.message(CommandStart())
    async def start(message: Message) -> None:
        await message.answer("دسترسی شما به ربات تأیید شد.")

    return router
