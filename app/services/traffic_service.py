from dataclasses import dataclass, replace
from decimal import Decimal, ROUND_HALF_UP, localcontext
from enum import StrEnum

from pydantic import SecretStr

from app.config import TrafficUnitMode
from app.database.models import Panel
from app.database.repositories.panels import PanelRepository
from app.panels.base import OutboundTraffic, PanelProtocolError, TrafficUnavailable, UnsupportedCapability
from app.services.panel_manager import Connection, PanelChanged, PanelManager


class TrafficScale(StrEnum):
    MB = "mb"
    GB = "gb"
    TB = "tb"


_EXPONENTS = {TrafficScale.MB: 2, TrafficScale.GB: 3, TrafficScale.TB: 4}


def unit_label(mode: TrafficUnitMode, scale: TrafficScale) -> str:
    prefix = scale.value[0].upper()
    return f"{prefix}iB" if mode is TrafficUnitMode.BINARY else f"{prefix}B"


def format_bytes(value: int, mode: TrafficUnitMode, scale: TrafficScale | None = None) -> str:
    base = 1024 if mode is TrafficUnitMode.BINARY else 1000
    if scale is None:
        scale = next(
            (unit for unit in (TrafficScale.TB, TrafficScale.GB) if value >= base ** _EXPONENTS[unit]),
            TrafficScale.MB,
        )
    factor = base ** _EXPONENTS[scale]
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

    async def read_outbounds(self, panel: Panel, *, code: SecretStr | None = None) -> OutboundSnapshot:
        async with self.panels.sessions() as session:
            repo = PanelRepository(session, self.panels.cipher)
            current = _require_same_panel(panel, await repo.get(panel.id))
            if current.panel_type != "sanaei":
                raise UnsupportedCapability("این گزارش برای خروجی‌های پنل ثنایی در دسترس است.")
            credentials = await repo.get_credentials(panel.id)
            if credentials is None:
                raise PanelChanged
            defaults = await repo.enabled_sources(panel.id, "outbound")
        connection = Connection(current.panel_type, current.panel_version, current.base_url, credentials)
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

    async def save_outbound_defaults(self, snapshot: OutboundSnapshot, selected: frozenset[str]) -> OutboundSnapshot:
        if selected - snapshot.available:
            raise TrafficUnavailable("خروجی‌های بدون آمار را از انتخاب پیش‌فرض حذف کنید.")
        async with self.panels.sessions.begin() as session:
            repo = PanelRepository(session, self.panels.cipher)
            if not await repo.set_default_sources(snapshot.panel, "outbound", selected):
                raise PanelChanged
            updated = await repo.get(snapshot.panel.id)
            assert updated is not None
        return replace(snapshot, panel=updated, defaults=selected)
