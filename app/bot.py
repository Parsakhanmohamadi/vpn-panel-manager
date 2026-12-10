from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import MemoryStorage, SimpleEventIsolation
from aiogram.fsm.strategy import FSMStrategy
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import Settings, TrafficUnitMode
from app.database.session import make_engine
from app.handlers.panels import make_panel_router

from app.handlers.start import make_start_router
from app.middlewares.auth import AuthMiddleware
from app.services.panel_manager import PanelManager
from app.services.security import CredentialCipher


def create_dispatcher(
    authorized_user_ids: frozenset[int],
    *,
    panel_manager: PanelManager | None = None,
    timezone: ZoneInfo = ZoneInfo("UTC"),
    traffic_unit_mode: TrafficUnitMode = TrafficUnitMode.DECIMAL,
) -> Dispatcher:
    dispatcher = Dispatcher(
        disable_fsm=True,
        storage=MemoryStorage(),
        fsm_strategy=FSMStrategy.USER_IN_CHAT,
        events_isolation=SimpleEventIsolation(),
    )
    dispatcher.update.outer_middleware(AuthMiddleware(authorized_user_ids))
    dispatcher.update.outer_middleware(dispatcher.fsm)
    dispatcher.include_router(make_start_router(management_enabled=panel_manager is not None))
    if panel_manager is not None:
        dispatcher["panel_manager"] = panel_manager
        dispatcher.include_router(make_panel_router(timezone=timezone, traffic_unit_mode=traffic_unit_mode))
    return dispatcher


async def run_bot(token: str, authorized_user_ids: frozenset[int], settings: Settings) -> None:
    cipher = CredentialCipher(settings.encryption_key_file)
    if not settings.database_path.is_file():
        raise FileNotFoundError("Run database migrations before starting the bot")
    engine = make_engine(settings.database_path)
    try:
        manager = PanelManager(
            async_sessionmaker(engine, expire_on_commit=False), cipher,
            timeout=settings.request_timeout, concurrency=settings.max_concurrent_requests,
            allowed_private_networks=settings.private_networks, ca_file=settings.ca_file,
        )
        await manager.page(0, 1)
        dispatcher = create_dispatcher(
            authorized_user_ids, panel_manager=manager, timezone=ZoneInfo(settings.display_timezone),
            traffic_unit_mode=settings.traffic_unit_mode,
        )
        async with Bot(token=token) as bot:
            await dispatcher.start_polling(
                bot,
                allowed_updates=["message", "callback_query"],
                close_bot_session=False,
            )
    finally:
        await engine.dispose()
