import asyncio
from functools import partial
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import MemoryStorage, SimpleEventIsolation
from aiogram.fsm.strategy import FSMStrategy
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import Settings
from app.database.models import PanelMonitorState, TelegramReportGroup
from app.database.session import make_engine
from app.handlers.monitor_alerts import send_monitor_alert
from app.handlers.panels import make_panel_router
from app.handlers.payment_checklist import make_checklist_router
from app.handlers.payments import make_payments_router
from app.handlers.start import make_start_router
from app.middlewares.auth import AuthMiddleware
from app.services.automatic_accounting import AutomaticAccounting
from app.services.group_reports import GroupReports
from app.services.monitoring import MonitorService
from app.services.monitoring_settings import MonitoringSettings
from app.services.panel_manager import PanelManager
from app.services.payments import PaymentService
from app.services.security import CredentialCipher


def create_dispatcher(
    authorized_user_ids: frozenset[int],
    *,
    panel_manager: PanelManager | None = None,
    monitoring_settings: MonitoringSettings | None = None,
    group_reports: GroupReports | None = None,
    timezone: ZoneInfo = ZoneInfo("UTC"),
) -> Dispatcher:
    dispatcher = Dispatcher(
        disable_fsm=True,
        storage=MemoryStorage(),
        fsm_strategy=FSMStrategy.USER_IN_CHAT,
        events_isolation=SimpleEventIsolation(),
    )
    dispatcher.update.outer_middleware(AuthMiddleware(authorized_user_ids, checklist_enabled=panel_manager is not None))
    dispatcher.update.outer_middleware(dispatcher.fsm)
    if panel_manager is not None:
        dispatcher["panel_manager"] = panel_manager
        reports = group_reports or GroupReports(panel_manager)
        dispatcher["group_reports"] = reports
        payments = PaymentService(panel_manager, reports)
        dispatcher["payments"] = payments
        dispatcher["automatic_accounting"] = AutomaticAccounting(panel_manager, reports, payments, authorized_user_ids)
        dispatcher.include_router(make_checklist_router())
        dispatcher.include_router(make_payments_router())
        panel_manager.error_reporter = reports.error
        dispatcher["monitoring_settings"] = monitoring_settings or MonitoringSettings(
            panel_manager.sessions, Settings(_env_file=None),
        )
        dispatcher.include_router(make_panel_router(timezone=timezone))

    dispatcher.include_router(make_start_router(management_enabled=panel_manager is not None))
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
            await session.execute(select(TelegramReportGroup.chat_id).limit(0))
        options = MonitoringSettings(manager.sessions, settings)
        timezone = ZoneInfo(settings.display_timezone)
        group_reports = GroupReports(manager)
        dispatcher = create_dispatcher(
            authorized_user_ids, panel_manager=manager, monitoring_settings=options, group_reports=group_reports, timezone=timezone,
        )
        await dispatcher["payments"].recover_interrupted()
        accounting = dispatcher["automatic_accounting"]
        await accounting.recover_interrupted()
        async with Bot(token=token) as bot:
            monitor = MonitorService(
                manager, options, partial(send_monitor_alert, bot, authorized_user_ids, timezone),
            )
            background = (
                asyncio.create_task(monitor.run()), asyncio.create_task(group_reports.run(bot)),
                asyncio.create_task(accounting.run(bot)),
            )
            try:
                await dispatcher.start_polling(
                    bot,
                    allowed_updates=["message", "callback_query"],
                    close_bot_session=False,
                )
            finally:
                for task in background:
                    task.cancel()
                await asyncio.gather(*background, return_exceptions=True)
                await monitor.close()
    finally:
        await engine.dispose()
