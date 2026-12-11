import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.exc import SQLAlchemyError

from app.database.models import Panel, PanelMonitorState
from app.database.repositories.panels import PanelRepository
from app.panels.base import BasePanelAdapter, PanelHealth, UnsupportedCapability
from app.services.monitoring_settings import MonitoringSettings
from app.services.panel_manager import Connection, ConnectionCheck, EditSnapshot, PanelChanged, PanelManager
from app.services.security import CredentialProtectionError

logger = logging.getLogger(__name__)
_TRANSIENT = {PanelHealth.OFFLINE, PanelHealth.TIMEOUT}
_RETRY_DELAYS = (0.5, 1.0)


@dataclass(frozen=True)
class MonitorTransition:
    panel: Panel
    outage_since: datetime
    checked_at: datetime
    recovered: bool


class MonitorService:
    def __init__(
        self, panels: PanelManager, settings: MonitoringSettings,
        notify: Callable[[MonitorTransition], Awaitable[None]],
    ) -> None:
        self.panels = panels
        self.settings = settings
        self.notify = notify
        self._cycle = asyncio.Lock()
        self._clients: dict[int, tuple[datetime, Connection, BasePanelAdapter]] = {}

    async def _client(self, snapshot: EditSnapshot) -> BasePanelAdapter | None:
        panel = snapshot.panel
        connection = snapshot.data.connection
        cached = self._clients.get(panel.id)
        identity = (panel.created_at, connection)
        if cached is not None:
            if cached[:2] == identity:
                return cached[2]
            await self._close_client(panel.id)
        try:
            client = self.panels.make_adapter(connection)
        except (OSError, ValueError, UnsupportedCapability):
            return None
        self._clients[panel.id] = (panel.created_at, connection, client)
        return client

    async def _close_client(self, panel_id: int) -> None:
        _, _, client = self._clients.pop(panel_id)
        await client.close()

    async def close(self) -> None:
        for panel_id in tuple(self._clients):
            await self._close_client(panel_id)

    async def _probe(self, snapshot: EditSnapshot) -> ConnectionCheck:
        adapter = await self._client(snapshot)
        result = await self.panels.check(snapshot.data.connection, adapter=adapter, panel_id=snapshot.panel.id)
        for delay in _RETRY_DELAYS:
            if result.status not in _TRANSIENT:
                break
            await asyncio.sleep(delay)
            result = await self.panels.check(snapshot.data.connection, adapter=adapter, panel_id=snapshot.panel.id)
        return result

    @staticmethod
    def _transition(
        panel: Panel, state: PanelMonitorState, result: ConnectionCheck, threshold: int,
    ) -> MonitorTransition | None:
        if result.status is PanelHealth.ONLINE:
            previous_outage = state.outage_since
            state.consecutive_failures = 0
            state.first_failure_at = None
            state.outage_since = None
            if previous_outage is not None:
                return MonitorTransition(panel, previous_outage, result.checked_at, recovered=True)
        elif result.status in _TRANSIENT:
            if state.outage_since is not None:
                return None
            state.consecutive_failures += 1
            if state.first_failure_at is None:
                state.first_failure_at = result.checked_at
            if state.consecutive_failures >= threshold:
                state.outage_since = state.first_failure_at
                return MonitorTransition(panel, state.outage_since, result.checked_at, recovered=False)
        elif state.outage_since is None:
            state.consecutive_failures = 0
            state.first_failure_at = None
        return None

    async def _record(
        self, panel: Panel, result: ConnectionCheck, threshold: int,
    ) -> MonitorTransition | None:
        async with self.panels.sessions.begin() as session:
            repo = PanelRepository(session, self.panels.cipher)
            if not await repo.update_check(
                panel, status=result.status.value, checked_at=result.checked_at, error=result.error,
            ):
                return None
            state = await session.get(PanelMonitorState, panel.id)
            if state is None:
                state = PanelMonitorState(panel_id=panel.id, consecutive_failures=0)
                session.add(state)
            return self._transition(panel, state, result, threshold)

    async def _check_panel(self, panel: Panel, threshold: int, notifications: bool) -> None:
        try:
            snapshot = await self.panels.edit_snapshot(panel.id)
            if snapshot.panel.created_at != panel.created_at:
                return
            result = await self._probe(snapshot)
            transition = await self._record(snapshot.panel, result, threshold)
        except PanelChanged:
            return
        except (CredentialProtectionError, SQLAlchemyError):
            logger.warning("Unable to record a panel monitoring observation")
            await self.panels.report_error(f"پنل {panel.id} — ذخیرهٔ نتیجهٔ پایش ناموفق بود.")
            return
        if notifications and transition is not None:
            await self.notify(transition)

    async def check_once(self) -> None:
        if self._cycle.locked():
            return
        async with self._cycle:
            options = await self.settings.get()
            panels = await self.panels.list_panels()
            for removed_id in self._clients.keys() - {panel.id for panel in panels}:
                await self._close_client(removed_id)
            await asyncio.gather(*(
                self._check_panel(panel, options.failure_threshold, options.notifications_enabled) for panel in panels
            ))

    async def run(self) -> None:
        while True:
            self.settings.interval_changed.clear()
            try:
                await self.check_once()
                delay = (await self.settings.get()).interval
            except SQLAlchemyError:
                logger.warning("Unable to run the panel monitoring cycle")
                await self.panels.report_error("اجرای چرخهٔ پایش وضعیت پنل‌ها ناموفق بود.")
                delay = self.settings.defaults.monitoring_interval
            try:
                await asyncio.wait_for(self.settings.interval_changed.wait(), timeout=delay)
            except TimeoutError:
                continue
