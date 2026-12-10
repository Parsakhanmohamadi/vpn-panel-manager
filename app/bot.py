from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import MemoryStorage, SimpleEventIsolation
from aiogram.fsm.strategy import FSMStrategy

from app.handlers.start import make_start_router
from app.middlewares.auth import AuthMiddleware


def create_dispatcher(authorized_user_ids: frozenset[int]) -> Dispatcher:
    dispatcher = Dispatcher(
        disable_fsm=True,
        storage=MemoryStorage(),
        fsm_strategy=FSMStrategy.USER_IN_CHAT,
        events_isolation=SimpleEventIsolation(),
    )
    dispatcher.update.outer_middleware(AuthMiddleware(authorized_user_ids))
    dispatcher.update.outer_middleware(dispatcher.fsm)
    dispatcher.include_router(make_start_router())
    return dispatcher


async def run_bot(token: str, authorized_user_ids: frozenset[int]) -> None:
    dispatcher = create_dispatcher(authorized_user_ids)
    async with Bot(token=token) as bot:
        await dispatcher.start_polling(
            bot,
            allowed_updates=["message", "callback_query"],
            close_bot_session=False,
        )
