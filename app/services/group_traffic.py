import asyncio
import hashlib
import json
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy.exc import SQLAlchemyError

from app.database.models import Panel
from app.panels.base import PanelError
from app.services.panel_manager import PanelChanged, PanelManager
from app.services.pricing import PanelConsumption, PricingService, active_tariff_numbers, format_tomans, price_report
from app.services.security import CredentialProtectionError
from app.services.traffic_service import TrafficService, format_bytes

INTERVAL = timedelta(hours=3)
SLOTS_PER_DAY = 8


@dataclass(frozen=True)
class CounterSample:
    panel: Panel
    counters: dict[str, int]
    issue: str | None = None

    @property
    def key(self) -> str:
        # SQLite can reuse IDs after a deletion.
        return f"{self.panel.id}/{self.panel.created_at.isoformat()}"

    def checkpoint(self) -> dict:
        panel = self.panel
        identity = json.dumps([panel.panel_type, panel.panel_version, panel.base_url])
        return {"source": hashlib.sha256(identity.encode()).hexdigest(), "counters": self.counters}


async def collect_samples(panels: PanelManager) -> list[CounterSample]:
    traffic = TrafficService(panels)

    async def read(panel: Panel) -> CounterSample:
        try:
            if panel.panel_type == "sanaei":
                snapshot = await traffic.read_outbounds(panel)
                samples = [sample for sample in snapshot.samples if not snapshot.defaults or sample.tag in snapshot.defaults]
                if not samples or snapshot.defaults - snapshot.available:
                    return CounterSample(panel, {}, "آمار بعضی خروجی‌های پنل در دسترس نیست.")
                counters = {}
                for sample in samples:
                    counters[f"upload/{sample.tag}"] = sample.upload_bytes
                    counters[f"download/{sample.tag}"] = sample.download_bytes
                return CounterSample(panel, counters)
            if panel.panel_type == "pasarguard":
                catalog = await traffic.read_admins(panel)
                usage = await traffic.read_admin_usage(panel, catalog.defaults or catalog.available)
                if usage.unavailable or not usage.samples:
                    return CounterSample(panel, {}, "آمار بعضی مدیران پنل در دسترس نیست.")
                return CounterSample(panel, {
                    str(sample.admin.id): sample.used_bytes for sample in usage.samples if sample.used_bytes is not None
                })
            return CounterSample(panel, {}, "این نوع پنل گزارش مصرف دوره‌ای ندارد.")
        except (PanelError, PanelChanged, CredentialProtectionError, SQLAlchemyError):
            return CounterSample(panel, {}, "خواندن شمارنده‌های پنل ممکن نشد.")

    return list(await asyncio.gather(*(read(panel) for panel in await panels.list_panels())))


def interval_bytes(previous: dict | None, current: dict) -> int | None:
    if not previous or previous["source"] != current["source"]:
        return None
    before, after = previous["counters"], current["counters"]
    if not after or before.keys() != after.keys() or any(after[key] < before[key] for key in after):
        return None
    return sum(after[key] - before[key] for key in after)


def record_interval(daily: dict, key: str, panel_name: str, used: int | None) -> None:
    row = daily.setdefault(key, {"name": panel_name, "bytes": 0, "slots": 0})
    row["name"] = panel_name
    if used is not None:
        row["bytes"] += used
        row["slots"] += 1


def daily_volume(day: str, daily: dict) -> list[str]:
    lines = [f"گزارش روزانهٔ مصرف | {day} | تهران"]
    for row in daily.values():
        used = format_bytes(row["bytes"]) if row["slots"] else "ناموجود"
        coverage = f" (پوشش {row['slots']} از {SLOTS_PER_DAY} بازه)" if row["slots"] < SLOTS_PER_DAY else ""
        lines.append(f"• {row['name']} — {used}{coverage}")
    return lines if daily else [*lines, "پنلی برای گزارش وجود ندارد."]


async def daily_cost(
    day: str, daily: dict, samples: list[CounterSample], pricing: PricingService,
) -> list[str]:
    lines = [f"حساب و کتاب | {day} | تهران", "جمع‌ها به تفکیک شمارهٔ تعرفه هستند."]
    readings = []
    for sample in samples:
        row = daily.get(sample.key)
        if row is not None:
            readings.append(PanelConsumption(
                sample.panel, row["bytes"] if row["slots"] else None, row["slots"] == SLOTS_PER_DAY,
            ))
    rated = await pricing.rates_for(readings)
    numbers = active_tariff_numbers(rated)
    for panel in rated:
        if all(rate.price is None for rate in panel.rates):
            lines.append(f"• {panel.reading.panel.name} — تعرفهٔ فعال در دسترس نیست.")
    missing = daily.keys() - {sample.key for sample in samples}
    for key in sorted(missing):
        lines.append(f"• {daily[key]['name']} — پنل یا تعرفهٔ آن در دسترس نیست.")
    for number in numbers:
        report = price_report(rated, number)
        lines.append(f"تعرفهٔ {number}")
        for charge in report.lines:
            name = charge.reading.panel.name
            if charge.amount is None:
                lines.append(f"• {name} — {charge.reason}")
            else:
                status = " (مصرف ناقص)" if not charge.reading.complete else ""
                lines.append(f"• {name} ({charge.tariff.name}) — {format_tomans(charge.amount)}{status}")
        total = format_tomans(report.total) if report.total is not None else "ناموجود"
        status = " (ناقص)" if report.incomplete or missing else ""
        lines.append(f"مجموع تعرفهٔ {number} — {total}{status}")
    if not numbers:
        lines.append("مجموع هزینه در دسترس نیست. تعرفهٔ فعالی برای پنل‌های گزارش وجود ندارد.")
    return lines
