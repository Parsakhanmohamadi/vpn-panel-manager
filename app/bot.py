import asyncio
from functools import partial
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import MemoryStorage, SimpleEventIsolation
from aiogram.fsm.strategy import FSMStrategy
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import Settings
from app.database.models import PanelMonitorState
from app.database.session import make_engine
from app.handlers.monitor_alerts import send_monitor_alert
from app.handlers.panels import make_panel_router

from app.handlers.start import make_start_router
from app.middlewares.auth import AuthMiddleware
from app.services.monitoring import MonitorService
from app.services.monitoring_settings import MonitoringSettings
from app.services.panel_manager import PanelManager
from app.services.security import CredentialCipher


def create_dispatcher(
    authorized_user_ids: frozenset[int],
    *,
    panel_manager: PanelManager | None = None,
    monitoring_settings: MonitoringSettings | None = None,
    timezone: ZoneInfo = ZoneInfo("UTC"),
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
        dispatcher["monitoring_settings"] = monitoring_settings or MonitoringSettings(
            panel_manager.sessions, Settings(_env_file=None),
        )
        dispatcher.include_router(make_panel_router(timezone=timezone))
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
        async with manager.sessions() as session:
            await session.execute(select(PanelMonitorState.panel_id).limit(0))
        options = MonitoringSettings(manager.sessions, settings)
        timezone = ZoneInfo(settings.display_timezone)
        dispatcher = create_dispatcher(
            authorized_user_ids, panel_manager=manager, monitoring_settings=options, timezone=timezone,
        )
        async with Bot(token=token) as bot:
            monitor = MonitorService(manager, options, partial(send_monitor_alert, bot, authorized_user_ids, timezone))
            background = asyncio.create_task(monitor.run())
            try:
                await dispatcher.start_polling(
                    bot,
                    allowed_updates=["message", "callback_query"],
                    close_bot_session=False,
                )
            finally:
                background.cancel()
                await asyncio.gather(background, return_exceptions=True)
                await monitor.close()
    finally:
        await engine.dispose()
