from collections.abc import Mapping
from dataclasses import dataclass, replace
from decimal import Decimal, ROUND_HALF_UP, localcontext
from enum import StrEnum

from pydantic import SecretStr

from app.config import TrafficUnitMode
from app.database.models import Panel
from app.database.repositories.panels import PanelRepository
from app.panels.base import (
    AdminDirectory, AdminScope, AdminTraffic, AdminTrafficReport, OutboundTraffic,
    PanelProtocolError, TrafficUnavailable, UnsupportedCapability,
)
from app.services.panel_manager import Connection, PanelChanged, PanelManager


class TrafficScale(StrEnum):
    MB = "mb"
    GB = "gb"
    TB = "tb"


_EXPONENTS = {TrafficScale.MB: 2, TrafficScale.GB: 3, TrafficScale.TB: 4}


def unit_label(mode: TrafficUnitMode, scale: TrafficScale) -> str:
    prefix = scale.value[0].upper()
    return f"{prefix}iB" if mode is TrafficUnitMode.BINARY else f"{prefix}B"


def bytes_per_unit(mode: TrafficUnitMode, scale: TrafficScale) -> int:
    base = 1024 if mode is TrafficUnitMode.BINARY else 1000
    return base ** _EXPONENTS[scale]


def format_bytes(value: int, mode: TrafficUnitMode, scale: TrafficScale | None = None) -> str:
    if scale is None:
        scale = next(
            (unit for unit in (TrafficScale.TB, TrafficScale.GB) if value >= bytes_per_unit(mode, unit)),
            TrafficScale.MB,
        )
    factor = bytes_per_unit(mode, scale)
    with localcontext() as context:
        context.prec = max(28, len(str(value)) + 8)
        amount = (Decimal(value) / factor).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if value > 0 and not amount:
        return f"<0.01 {unit_label(mode, scale)}"
    return f"{amount:,.2f} {unit_label(mode, scale)}"


@dataclass(frozen=True)
class OutboundSnapshot:
    panel: Panel
    samples: tuple[OutboundTraffic, ...]
    defaults: frozenset[str]

    @property
    def available(self) -> frozenset[str]:
        return frozenset(sample.tag for sample in self.samples)


@dataclass(frozen=True)
class OutboundReport:
    samples: tuple[OutboundTraffic, ...]
    missing: frozenset[str]

    @property
    def total_bytes(self) -> int | None:
        return sum(sample.total_bytes for sample in self.samples) if self.samples else None


def build_outbound_report(snapshot: OutboundSnapshot, selected: frozenset[str]) -> OutboundReport:
    return OutboundReport(tuple(sample for sample in snapshot.samples if sample.tag in selected),
                          selected - snapshot.available)


@dataclass(frozen=True)
class AdminSnapshot:
    panel: Panel
    directory: AdminDirectory
    defaults: frozenset[int]

    @property
    def available(self) -> frozenset[int]:
        return frozenset(admin.id for admin in self.directory.admins)


@dataclass(frozen=True)
class AdminUsage:
    samples: tuple[AdminTraffic, ...]
    missing: frozenset[int]
    scope: AdminScope

    @property
    def total_bytes(self) -> int | None:
        used = [sample.used_bytes for sample in self.samples if sample.used_bytes is not None]
        return sum(used) if used else None

    @property
    def unavailable(self) -> int:
        return len(self.missing) + sum(sample.used_bytes is None for sample in self.samples)


def build_admin_usage(report: AdminTrafficReport, selected: frozenset[int]) -> AdminUsage:
    ids = {sample.admin.id for sample in report.samples}
    if len(ids) != len(report.samples) or ids - selected or set(report.missing_admin_ids) != selected - ids:
        raise PanelProtocolError("شناسه‌های گزارش مصرف مدیران پاسارگارد معتبر نیست.")
    return AdminUsage(report.samples, selected - ids, report.scope)


def _require_same_panel(expected: Panel, actual: Panel | None) -> Panel:
    if actual is None or (actual.created_at, actual.updated_at) != (expected.created_at, expected.updated_at):
        raise PanelChanged
    return actual


class TrafficService:
    def __init__(self, panels: PanelManager) -> None:
        self.panels = panels

    async def ensure_current(self, panel: Panel) -> None:
        current, _ = await self.panels.panel(panel.id)
        _require_same_panel(panel, current)

    async def _load_panel(
        self, panel: Panel, panel_type: str, *, source_type: str | None = None
    ) -> tuple[Panel, Connection, frozenset[str]]:
        async with self.panels.sessions() as session:
            repo = PanelRepository(session, self.panels.cipher)
            current = _require_same_panel(panel, await repo.get(panel.id))
            if current.panel_type != panel_type:
                raise UnsupportedCapability("این نوع گزارش برای پنل انتخابی در دسترس نیست.")
            credentials = await repo.get_credentials(panel.id)
            if credentials is None:
                raise PanelChanged
            defaults = await repo.enabled_sources(panel.id, source_type) if source_type else frozenset()
        return current, Connection(current.panel_type, current.panel_version, current.base_url, credentials), defaults

    async def default_sources(self, panel: Panel, source_type: str) -> frozenset[str]:
        async with self.panels.sessions() as session:
            repo = PanelRepository(session, self.panels.cipher)
            _require_same_panel(panel, await repo.get(panel.id))
            return await repo.enabled_sources(panel.id, source_type)

    async def read_outbounds(self, panel: Panel, *, code: SecretStr | None = None) -> OutboundSnapshot:
        current, connection, defaults = await self._load_panel(panel, "sanaei", source_type="outbound")
        try:
            async with self.panels.open_adapter(connection) as adapter:
                if code is not None:
                    await adapter.authenticate(two_factor_code=code)
                samples = await adapter.get_outbound_traffic()
        except (ValueError, OSError):
            raise PanelProtocolError("آدرس یا تنظیمات امنیتی پنل معتبر نیست.") from None
        if not samples:
            raise TrafficUnavailable("آمار خروجی‌های پنل موجود نیست.")
        if len({sample.tag for sample in samples}) != len(samples):
            raise PanelProtocolError("آمار پنل دارای برچسب خروجی تکراری است.")
        await self.ensure_current(current)
        return OutboundSnapshot(current, samples, defaults)

    async def read_admins(self, panel: Panel) -> AdminSnapshot:
        current, connection, defaults = await self._load_panel(panel, "pasarguard", source_type="admin")
        try:
            async with self.panels.open_adapter(connection) as adapter:
                directory = await adapter.get_admins()
        except (ValueError, OSError):
            raise PanelProtocolError("آدرس یا تنظیمات امنیتی پنل معتبر نیست.") from None
        if len({admin.id for admin in directory.admins}) != len(directory.admins):
            raise PanelProtocolError("فهرست پاسارگارد دارای شناسهٔ مدیر تکراری است.")
        await self.ensure_current(current)
        ids = frozenset(int(value) for value in defaults if value.isascii() and value.isdecimal())
        return AdminSnapshot(current, directory, ids)

    async def read_admin_usage(self, panel: Panel, selected: frozenset[int]) -> AdminUsage:
        if not selected:
            raise TrafficUnavailable("دست‌کم یک ادمین انتخاب کنید.")
        current, connection, _ = await self._load_panel(panel, "pasarguard")
        try:
            async with self.panels.open_adapter(connection) as adapter:
                report = await adapter.get_admin_traffic(tuple(sorted(selected)))
        except (ValueError, OSError):
            raise PanelProtocolError("آدرس یا تنظیمات امنیتی پنل معتبر نیست.") from None
        await self.ensure_current(current)
        return build_admin_usage(report, selected)

    async def _replace_defaults(self, panel: Panel, source_type: str, labels: Mapping[str, str]) -> Panel:
        async with self.panels.sessions.begin() as session:
            repo = PanelRepository(session, self.panels.cipher)
            if not await repo.set_default_sources(panel, source_type, labels):
                raise PanelChanged
            updated = await repo.get(panel.id)
            assert updated is not None
        return updated

    async def save_outbound_defaults(self, snapshot: OutboundSnapshot, selected: frozenset[str]) -> OutboundSnapshot:
        if selected - snapshot.available:
            raise TrafficUnavailable("خروجی‌های بدون آمار را از انتخاب پیش‌فرض حذف کنید.")
        updated = await self._replace_defaults(snapshot.panel, "outbound", {tag: tag for tag in selected})
        return replace(snapshot, panel=updated, defaults=selected)

    async def save_admin_defaults(self, snapshot: AdminSnapshot, selected: frozenset[int]) -> AdminSnapshot:
        current = await self.read_admins(snapshot.panel)
        if selected - current.available:
            raise TrafficUnavailable("بعضی ادمین‌های انتخاب‌شده دیگر قابل مشاهده نیستند. فهرست را تازه‌سازی کنید.")
        labels = {str(admin.id): admin.username for admin in current.directory.admins if admin.id in selected}
        updated = await self._replace_defaults(current.panel, "admin", labels)
        return replace(current, panel=updated, defaults=selected)
