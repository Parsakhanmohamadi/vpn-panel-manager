from aiogram import Router
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import Message

from app.keyboards.panels import main_menu


def make_start_router(*, management_enabled: bool = False) -> Router:
    router = Router(name="start")

    @router.message(CommandStart())
    async def start(message: Message, state: FSMContext) -> None:
        await state.clear()
        await message.answer(
            "دسترسی شما به ربات تأیید شد.",
            reply_markup=main_menu() if management_enabled else None,
        )

    return router
