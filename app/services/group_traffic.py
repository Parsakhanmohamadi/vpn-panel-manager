import asyncio
import hashlib
import json
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, localcontext

from sqlalchemy.exc import SQLAlchemyError

from app.database.models import Panel
from app.panels.base import AdminScope, PanelError
from app.services.panel_manager import PanelChanged, PanelManager
from app.services.pricing import (
    PanelConsumption, PricingService, RatedPanel, TariffRate, active_tariff_numbers, calculate_charge, format_tomans,
    price_report,
)
from app.services.security import CredentialProtectionError
from app.services.report_layout import report_label, report_section
from app.services.traffic_service import TrafficService, format_bytes

INTERVAL = timedelta(hours=3)
SLOTS_PER_DAY = 8
HOURS_PER_SLOT = 3


@dataclass(frozen=True)
class AdminCounter:
    name: str
    status: str | None
    bytes: int | None
    lifetime: bool


@dataclass(frozen=True)
class CounterSample:
    panel: Panel
    counters: dict[str, int]
    issue: str | None = None
    admins: dict[str, AdminCounter] | None = None
    scope: AdminScope | None = None

    @property
    def key(self) -> str:
        # SQLite can reuse IDs after a deletion.
        return f"{self.panel.id}/{self.panel.created_at.isoformat()}"

    def checkpoint(self) -> dict:
        panel = self.panel
        identity = json.dumps([panel.panel_type, panel.panel_version, panel.base_url])
        checkpoint = {"source": hashlib.sha256(identity.encode()).hexdigest(), "counters": self.counters}
        if self.admins is not None:
            checkpoint["admins"] = {key: [admin.bytes, admin.lifetime] for key, admin in self.admins.items()}
            checkpoint["scope"] = self.scope
        return checkpoint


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
                if not catalog.available:
                    return CounterSample(panel, {}, admins={}, scope=catalog.directory.scope)
                usage = await traffic.read_admin_usage(panel, catalog.available)
                by_id = {sample.admin.id: sample for sample in usage.samples}
                selected = catalog.defaults or catalog.available
                counters = {
                    str(admin_id): by_id[admin_id].used_bytes for admin_id in selected
                    if admin_id in by_id and by_id[admin_id].used_bytes is not None
                }
                admins = {}
                for admin in catalog.directory.admins:
                    sample = by_id.get(admin.id)
                    if sample is None:
                        admins[str(admin.id)] = AdminCounter(admin.username, admin.status, None, False)
                        continue
                    lifetime = sample.lifetime_used_bytes is not None
                    used = sample.lifetime_used_bytes if lifetime else sample.used_bytes
                    admins[str(admin.id)] = AdminCounter(
                        sample.admin.username, sample.admin.status or admin.status, used, lifetime,
                    )
                issue = None
                if usage.unavailable or len(counters) != len(selected):
                    issue = "آمار بعضی مدیران پنل در دسترس نیست."
                return CounterSample(panel, counters if len(counters) == len(selected) else {}, issue, admins, usage.scope)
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


def record_pasarguard_interval(daily: dict, sample: CounterSample, previous: dict | None) -> None:
    row = daily.get(sample.key)
    if row is None or "admins" not in row:
        # Earlier releases stored a sum of only the configured default admins.
        row = {"name": sample.panel.name, "bytes": 0, "slots": 0, "complete_slots": 0, "admins": {}}
        daily[sample.key] = row
    if sample.admins is None:
        return
    row.update(name=sample.panel.name, scope=sample.scope, visible=list(sample.admins))
    current = sample.checkpoint()
    before = previous.get("admins") if previous and previous["source"] == current["source"] else None
    deltas = []
    for key, admin in sample.admins.items():
        admin_row = row["admins"].setdefault(key, {"bytes": 0, "slots": 0})
        admin_row.update(name=admin.name, status=admin.status)
        last = before.get(key) if before is not None else None
        if last and last[0] is not None and admin.bytes is not None and last[1] == admin.lifetime and last[0] <= admin.bytes:
            delta = admin.bytes - last[0]
            admin_row["bytes"] += delta
            admin_row["slots"] += 1
            deltas.append(delta)
    empty_panel = before == {} and not sample.admins and previous.get("scope") == sample.scope == AdminScope.ALL
    if deltas or empty_panel:
        row["bytes"] += sum(deltas)
        row["slots"] += 1
    if (before is not None and before.keys() == sample.admins.keys()
            and len(deltas) == len(sample.admins) and previous.get("scope") == sample.scope == AdminScope.ALL):
        row["complete_slots"] += 1


async def daily_rates(daily: dict, samples: list[CounterSample], pricing: PricingService) -> dict[str, RatedPanel]:
    readings = []
    keys = []
    for sample in samples:
        row = daily.get(sample.key)
        if row is not None:
            keys.append(sample.key)
            readings.append(PanelConsumption(
                sample.panel, row["bytes"] if row["slots"] else None,
                row.get("complete_slots", row["slots"]) == SLOTS_PER_DAY,
            ))
    return dict(zip(keys, await pricing.rates_for(readings), strict=True))


def _average_per_hour(used: int, slots: int) -> str:
    with localcontext() as context:
        context.prec = max(40, len(str(used)) + 15)
        return format_bytes(Decimal(used) / (slots * HOURS_PER_SLOT))


def _daily_breakdown(row: dict, rates: tuple[TariffRate, ...]) -> list[str]:
    slots = row["slots"]
    result = [
        f"📦 مصرف روز: {format_bytes(row['bytes']) if slots else 'ناموجود'}",
        f"⏱ میانگین ساعتی: {_average_per_hour(row['bytes'], slots) + ' در ساعت' if slots else 'ناموجود'}",
    ]
    complete = row.get("complete_slots", slots)
    if complete < SLOTS_PER_DAY:
        result.append(f"⚠️ پوشش کامل: {complete} از {SLOTS_PER_DAY} بازهٔ سه‌ساعته"
                      + (f" | بازه‌های دارای داده: {slots}" if slots != complete else ""))
    for rate in rates:
        if rate.price is not None:
            cost = format_tomans(calculate_charge(row["bytes"], rate.price)) if slots else "ناموجود"
            result.append(f"💰 تعرفهٔ {rate.number} · {report_label(rate.name)}: {cost}")
    if not any(rate.price is not None for rate in rates):
        result.append("💰 هزینه: تعرفهٔ فعال در دسترس نیست.")
    return result


def hourly_pasarguard(title: str, period: str, sample: CounterSample, previous: dict | None) -> list[str]:
    rows: dict = {}
    record_pasarguard_interval(rows, sample, previous)
    row = rows[sample.key]
    volume = format_bytes(row["bytes"]) if row["slots"] else "ناموجود"
    heading = report_section(f"پاسارگارد · {report_label(sample.panel.name)}")
    lines = [f"{title}\n{period}\n\n{heading}", f"📦 مجموع مصرف پنل پاسارگارد: {volume}"]
    if sample.admins is None:
        return [*lines, "آمار ادمین‌ها در دسترس نیست."]
    if row["complete_slots"] == 0:
        lines.append("⚠️ گزارش بازه ناقص است.")
    if sample.scope != AdminScope.ALL:
        lines.append("🔎 دامنهٔ گزارش به ادمین‌های قابل مشاهده محدود است.")
    if not sample.admins:
        lines.append("ادمینی برای گزارش وجود ندارد.")
    if row["admins"]:
        lines.extend(("", report_section("مصرف ادمین‌ها")))
    for admin in sorted(row["admins"].values(), key=lambda item: item["name"].casefold()):
        used = format_bytes(admin["bytes"]) if admin["slots"] else "ناموجود"
        lines.append(f"• {report_label(admin['name'])} — {used}")
    return lines


def daily_volume(day: str, daily: dict, rated: dict[str, RatedPanel]) -> list[list[str]]:
    title = "📊 گزارش روزانه"
    next_day = date.fromisoformat(day) + timedelta(days=1)
    period = f"بازهٔ تهران • {day} 00:00 تا {next_day} 00:00"
    reports = []
    for key, row in daily.items():
        heading = report_section(report_label(row["name"]))
        lines = [f"{title}\n{period}\n\n{heading}"]
        rates = rated[key].rates if key in rated else ()
        admins = row.get("admins")
        if admins is None:
            lines.extend(_daily_breakdown(row, rates))
        else:
            visible = row.get("visible", [])
            active = sorted(
                (admins[identifier] for identifier in visible if admins[identifier]["status"] == "active"),
                key=lambda admin: admin["name"].casefold(),
            )
            lines.append("جمع کل پنل پاسارگارد")
            lines.extend(_daily_breakdown(row, rates))
            if row.get("scope") != AdminScope.ALL:
                lines.append("🔎 دامنهٔ گزارش به ادمین‌های قابل مشاهده محدود است.")
            lines.extend(("", report_section("ادمین‌های پاسارگارد"),
                          f"ادمین‌های فعال: {len(active)} • ادمین‌های قابل مشاهده: {len(visible)}"))
            if any(admins[identifier]["status"] is None for identifier in visible):
                lines.append("وضعیت فعالیت بعضی ادمین‌ها در پاسخ پنل مشخص نبود.")
            if len(active) != len(visible):
                lines.append("جمع پنل، مصرف ثبت‌شدهٔ سایر ادمین‌ها را هم در بر می‌گیرد.")
            for admin in active:
                lines.append("\n".join(("", report_section(f"ادمین · {report_label(admin['name'])}"),
                                         *_daily_breakdown(admin, rates))))
        reports.append(lines)
    return reports or [[title, period, "", "پنلی برای گزارش وجود ندارد."]]


def daily_cost(day: str, daily: dict, rated_by_key: dict[str, RatedPanel]) -> list[str]:
    lines = [f"💰 حساب و کتاب\nتاریخ گزارش • {day} تهران"]
    rated = tuple(rated_by_key.values())
    numbers = active_tariff_numbers(rated)
    unavailable = [
        f"• {report_label(panel.reading.panel.name)} — تعرفهٔ فعال در دسترس نیست."
        for panel in rated if all(rate.price is None for rate in panel.rates)
    ]
    missing = daily.keys() - rated_by_key.keys()
    unavailable.extend(
        f"• {report_label(daily[key]['name'])} — پنل یا تعرفهٔ آن در دسترس نیست." for key in sorted(missing)
    )
    if unavailable:
        lines.extend(("", report_section("موارد بدون تعرفه"), *unavailable))
    for number in numbers:
        report = price_report(rated, number)
        lines.extend(("", report_section(f"تعرفهٔ {number}")))
        for charge in report.lines:
            name = report_label(charge.reading.panel.name)
            if charge.amount is None:
                lines.append(f"• {name} — {charge.reason}")
            else:
                status = " (مصرف ناقص)" if not charge.reading.complete else ""
                lines.append(f"• {name} ({report_label(charge.tariff.name)}) — {format_tomans(charge.amount)}{status}")
        total = format_tomans(report.total) if report.total is not None else "ناموجود"
        status = " (ناقص)" if report.incomplete or missing else ""
        lines.append(report_section(f"مجموع تعرفهٔ {number} — {total}{status}"))
    if not numbers:
        lines.append("مجموع هزینه در دسترس نیست. تعرفهٔ فعالی برای پنل‌های گزارش وجود ندارد.")
    return lines
