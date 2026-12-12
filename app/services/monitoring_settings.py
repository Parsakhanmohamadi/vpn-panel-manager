import asyncio
from dataclasses import dataclass

from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.database.models import BotSetting


DEFAULT_HOURLY_REPORT_HOURS = 3


@dataclass(frozen=True)
class MonitorOptions:
    interval: int
    failure_threshold: int
    notifications_enabled: bool
    hourly_report_hours: int


class MonitoringSettings:
    def __init__(self, sessions: async_sessionmaker[AsyncSession], defaults: Settings) -> None:
        self.sessions = sessions
        self.defaults = defaults
        self.interval_changed = asyncio.Event()

    def _options(self, record: BotSetting | None) -> MonitorOptions:
        values = record or self.defaults
        hours = record.hourly_report_hours if record is not None else DEFAULT_HOURLY_REPORT_HOURS
        return MonitorOptions(values.monitoring_interval, values.failure_threshold, values.notifications_enabled, hours)

    async def get(self) -> MonitorOptions:
        async with self.sessions() as session:
            return self._options(await session.get(BotSetting, 1))

    async def update(
        self, *, interval: int | None = None, failure_threshold: int | None = None,
        notifications_enabled: bool | None = None, hourly_report_hours: int | None = None,
    ) -> MonitorOptions:
        changes = {
            field: value for field, value in {
                "monitoring_interval": interval, "failure_threshold": failure_threshold,
                "notifications_enabled": notifications_enabled, "hourly_report_hours": hourly_report_hours,
            }.items() if value is not None
        }
        if not changes:
            return await self.get()
        for value in (interval, failure_threshold):
            if value is not None and (type(value) is not int or not 1 <= value < 2**63):
                raise ValueError("مقدار باید عدد صحیح مثبت باشد.")
        if hourly_report_hours is not None and (type(hourly_report_hours) is not int or not 1 <= hourly_report_hours <= 24):
            raise ValueError("فاصلهٔ گزارش ساعتی باید بین ۱ تا ۲۴ ساعت باشد.")
        defaults = self.defaults
        initial = {
            "id": 1, "monitoring_interval": defaults.monitoring_interval,
            "failure_threshold": defaults.failure_threshold, "notifications_enabled": defaults.notifications_enabled,
            "traffic_unit_mode": "binary", "request_timeout": defaults.request_timeout,
            "max_concurrent_requests": defaults.max_concurrent_requests, "display_timezone": defaults.display_timezone,
        }
        async with self.sessions.begin() as session:
            await session.execute(insert(BotSetting).values(**(initial | changes)).on_conflict_do_update(
                index_elements=[BotSetting.id], set_=changes,
            ))
            options = self._options(await session.get(BotSetting, 1))
        if interval is not None:
            self.interval_changed.set()
        return options
