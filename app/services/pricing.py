from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP, localcontext

from sqlalchemy import select

from app.database.models import Panel, Tariff
from app.database.repositories.panels import TARIFF_NAMES, PanelRepository
from app.services.panel_manager import PanelChanged, PanelManager
from app.services.traffic_service import BYTES_PER_GB, AdminUsage, OutboundReport


@dataclass(frozen=True)
class TariffRate:
    number: int
    name: str
    price: int | None = None


@dataclass(frozen=True)
class TariffProfile:
    panel: Panel
    tariffs: tuple[TariffRate, ...]


@dataclass(frozen=True)
class PanelConsumption:
    panel: Panel
    used_bytes: int | None
    complete: bool
    unavailable_reason: str | None = None
    counters: dict[str, int] | None = None
    admin_names: dict[str, str] | None = None


@dataclass(frozen=True)
class PricingInput:
    readings: tuple[PanelConsumption, ...]
    measured_at: datetime
    tag_id: int | None = None
    tag_name: str | None = None


@dataclass(frozen=True)
class RatedPanel:
    reading: PanelConsumption
    rates: tuple[TariffRate, ...]
    rates_unavailable: str | None = None


@dataclass(frozen=True)
class CostLine:
    reading: PanelConsumption
    tariff: TariffRate | None
    amount: Decimal | None
    reason: str | None = None


@dataclass(frozen=True)
class TariffCosts:
    number: int
    lines: tuple[CostLine, ...]

    @property
    def total(self) -> Decimal | None:
        charges = [line.amount for line in self.lines if line.amount is not None]
        if not charges:
            return None
        with localcontext() as context:
            context.prec = max(40, max(value.adjusted() for value in charges) + 35 + len(str(len(charges))))
            return sum(charges, Decimal(0))

    @property
    def incomplete(self) -> bool:
        return any(line.amount is None or not line.reading.complete for line in self.lines)


def traffic_counters(usage: OutboundReport | AdminUsage | None) -> dict[str, int]:
    if isinstance(usage, OutboundReport):
        return {sample.tag: sample.total_bytes for sample in usage.samples}
    if isinstance(usage, AdminUsage):
        return {str(sample.admin.id): sample.used_bytes for sample in usage.samples if sample.used_bytes is not None}
    return {}


def parse_tariff_price(text: str) -> int:
    digits = text.strip().translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
    if not digits.isascii() or not digits.isdecimal() or len(digits) > 19 or int(digits) > 2**63 - 1:
        raise ValueError("قیمت را به تومان و به‌صورت عدد صحیح غیرمنفی وارد کنید.")
    return int(digits)


def calculate_charge(used_bytes: int, price: int) -> Decimal:
    with localcontext() as context:
        context.prec = max(40, len(str(used_bytes)) + len(str(price)) + 32)
        return Decimal(used_bytes) * Decimal(price) / BYTES_PER_GB


def format_tomans(amount: Decimal) -> str:
    with localcontext() as context:
        context.prec = max(40, amount.adjusted() + 3)
        rounded = amount.quantize(Decimal(1), rounding=ROUND_HALF_UP)
    if amount > 0 and not rounded:
        return "کمتر از ۱ تومان"
    return f"{rounded:,.0f} تومان"


def _tariff_rates(records: Sequence[Tariff]) -> tuple[TariffRate, ...]:
    by_number = {record.tariff_number: record for record in records}
    rates = []
    for number, name in enumerate(TARIFF_NAMES, start=1):
        record = by_number.get(number)
        if record is None:
            rates.append(TariffRate(number, name))
        else:
            price = record.price_per_gb if record.is_enabled and record.price_per_gb > 0 else None
            rates.append(TariffRate(number, record.tariff_name, price))
    return tuple(rates)


def active_tariff_numbers(panels: Sequence[RatedPanel]) -> tuple[int, ...]:
    return tuple(sorted({rate.number for panel in panels for rate in panel.rates if rate.price is not None}))


def price_report(panels: Sequence[RatedPanel], number: int) -> TariffCosts:
    lines = []
    for panel in panels:
        reading = panel.reading
        rate = next((rate for rate in panel.rates if rate.number == number and rate.price is not None), None)
        if reading.used_bytes is None:
            reason = reading.unavailable_reason or "آمار معتبر مصرف در دسترس نیست."
            lines.append(CostLine(reading, rate, None, reason))
        elif rate is None or rate.price is None:
            reason = panel.rates_unavailable or "این تعرفه برای پنل فعال نیست."
            lines.append(CostLine(reading, None, None, reason))
        else:
            lines.append(CostLine(reading, rate, calculate_charge(reading.used_bytes, rate.price)))
    return TariffCosts(number, tuple(lines))


class PricingService:
    def __init__(self, panels: PanelManager) -> None:
        self.panels = panels

    async def profile(self, panel_id: int) -> TariffProfile:
        async with self.panels.sessions() as session:
            repo = PanelRepository(session, self.panels.cipher)
            panel = await repo.get(panel_id)
            if panel is None:
                raise PanelChanged
            records = list(await session.scalars(select(Tariff).where(Tariff.panel_id == panel_id)))
        return TariffProfile(panel, _tariff_rates(records))

    async def edit(
        self, panel: Panel, number: int, *, name: str | None = None, price: int | None = None,
    ) -> TariffProfile:
        if number not in (1, 2, 3) or (name is None) == (price is None):
            raise ValueError("تعرفه یا فیلد ویرایش معتبر نیست.")
        if name is not None:
            name = name.strip()
            if not name or len(name) > 64 or name.splitlines() != [name]:
                raise ValueError("نام تعرفه باید در یک خط و حداکثر ۶۴ نویسه باشد.")
        if price is not None and (type(price) is not int or not 0 <= price < 2**63):
            raise ValueError("قیمت تعرفه باید عدد صحیح غیرمنفی باشد.")
        async with self.panels.sessions.begin() as session:
            repo = PanelRepository(session, self.panels.cipher)
            if not await repo.update_tariff(panel, number, name=name, price=price):
                raise PanelChanged
            updated = await repo.get(panel.id)
            assert updated is not None
            records = list(await session.scalars(select(Tariff).where(Tariff.panel_id == panel.id)))
            profile = TariffProfile(updated, _tariff_rates(records))
        return profile

    async def rates_for(self, readings: Sequence[PanelConsumption]) -> tuple[RatedPanel, ...]:
        by_id: dict[int, list[Tariff]] = {}
        identities = {}
        async with self.panels.sessions() as session:
            rows = await session.execute(
                select(Panel.id, Panel.created_at, Panel.panel_type, Panel.panel_version, Panel.base_url, Tariff)
                .outerjoin(Tariff, Tariff.panel_id == Panel.id)
                .where(Panel.id.in_([reading.panel.id for reading in readings]))
            )
            for panel_id, created, panel_type, version, base_url, record in rows:
                identities[panel_id] = (created, panel_type, version, base_url)
                if record is not None:
                    by_id.setdefault(panel_id, []).append(record)

        panels = []
        for reading in readings:
            panel = reading.panel
            identity = (panel.created_at, panel.panel_type, panel.panel_version, panel.base_url)
            if identities.get(panel.id) != identity:
                panels.append(RatedPanel(reading, (), "پنل یا مقصد اتصال آن تغییر کرده است. گزارش تازه بگیرید."))
            else:
                panels.append(RatedPanel(reading, _tariff_rates(by_id.get(panel.id, []))))
        return tuple(panels)
