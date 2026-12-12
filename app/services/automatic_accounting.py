from __future__ import annotations

import asyncio
import logging
import secrets
from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal, localcontext

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from app.database.models import AutomaticRun, AutomaticSchedule, Panel, Payment, utc_now
from app.panels.base import PanelError
from app.services.accounting_calendar import RULE_LABELS, accounting_time, next_cutoff, next_full_hour
from app.services.group_reports import GroupReports, GroupSetupError, enqueue, enqueue_checklist
from app.services.panel_manager import EditSnapshot, PanelChanged, PanelManager
from app.services.panel_tags import PanelTags
from app.services.payments import QUOTE_LIFETIME, PaymentError, PaymentService
from app.services.pricing import PricingService, calculate_charge, format_tomans
from app.services.report_layout import report_label, report_section
from app.services.security import CredentialProtectionError
from app.services.traffic_service import TrafficService, format_bytes

SETTLEMENT_GRACE = timedelta(minutes=2)
logger = logging.getLogger(__name__)


class AutomaticAccountingError(Exception):
    pass


def _target(snapshot: EditSnapshot) -> dict:
    panel = snapshot.panel
    return {
        "name": panel.name, "created": panel.created_at.isoformat(),
        "kind": panel.panel_type, "version": panel.panel_version, "url": panel.base_url,
    }


def _amount(result: dict) -> Decimal:
    return calculate_charge(result["bytes"], result["price"])


class AutomaticAccounting:
    def __init__(
        self, panels: PanelManager, groups: GroupReports, payments: PaymentService, authorized: frozenset[int],
    ) -> None:
        self.panels, self.groups, self.payments = panels, groups, payments
        self.sessions, self.authorized = panels.sessions, authorized

    async def list(self) -> list[AutomaticSchedule]:
        async with self.sessions() as session:
            return list(await session.scalars(
                select(AutomaticSchedule).where(AutomaticSchedule.status != "paused").order_by(AutomaticSchedule.id)
            ))

    async def pause(self, schedule_id: int) -> bool:
        async with self.sessions.begin() as session:
            result = await session.execute(update(AutomaticSchedule).where(
                AutomaticSchedule.id == schedule_id, AutomaticSchedule.status.in_(("active", "arming")),
            ).values(status="paused"))
            return bool(result.rowcount)

    async def _counters(self, panel: Panel, source: str) -> dict[str, int]:
        traffic = TrafficService(self.panels)
        if panel.panel_type == "sanaei":
            snapshot = await traffic.read_outbounds(panel)
            counters = {sample.tag: sample.total_bytes for sample in snapshot.samples}
            if counters and "-alltags-" not in counters:
                return counters
        elif panel.panel_type == "pasarguard" and source.isascii() and source.isdecimal() and len(source) <= 19:
            usage = await traffic.read_admin_usage(panel, frozenset({int(source)}))
            if not usage.unavailable and usage.total_bytes is not None:
                return {source: usage.total_bytes}
        raise AutomaticAccountingError("دریافت شمارندهٔ معتبر برای منبع انتخاب‌شده ممکن نشد.")

    async def create(
        self, bot: Bot, actor: int, panel_id: int, source: str, rule: str, hours: int | None, tariff: int,
    ) -> AutomaticSchedule:
        if actor not in self.authorized or rule not in RULE_LABELS or tariff not in (1, 2, 3):
            raise AutomaticAccountingError("برنامه یا تعرفهٔ انتخابی معتبر نیست.")
        if rule == "hours" and (type(hours) is not int or not 1 <= hours <= 1000):
            raise AutomaticAccountingError("فاصلهٔ دلخواه باید عددی بین ۱ تا ۱۰۰۰ ساعت باشد.")
        snapshot = await self.panels.edit_snapshot(panel_id)
        if not snapshot.data.tariffs[tariff - 1]:
            raise AutomaticAccountingError("تعرفهٔ انتخابی برای این پنل فعال نیست.")
        sanaei = snapshot.panel.panel_type == "sanaei"
        if sanaei != (source == "*") or snapshot.panel.panel_type not in {"sanaei", "pasarguard"}:
            raise AutomaticAccountingError("منبع انتخاب‌شده با پنل سازگار نیست.")
        group = await self.groups.payment_destination(bot, actor, backups=sanaei)
        counters = await self._counters(snapshot.panel, source)
        now = utc_now()
        arming = rule == "hours"
        schedule = AutomaticSchedule(
            panel_id=panel_id, target_key=snapshot.panel.base_url, source_key=source, actor_id=actor, chat_id=group.chat_id,
            status="arming" if arming else "active", rule=rule, hours=hours, tariff=tariff,
            due_at=next_full_hour(now) if arming else next_cutoff(now, rule),
            period_start=None if arming else now, target=_target(snapshot), baseline={} if arming else counters,
        )
        try:
            async with self.sessions.begin() as session:
                session.add(schedule)
        except IntegrityError:
            raise AutomaticAccountingError("برای این پنل یا ادمین، برنامهٔ فعالی وجود دارد.") from None
        return schedule

    async def _check_target(self, bot: Bot, schedule: AutomaticSchedule) -> tuple[EditSnapshot, int]:
        if schedule.actor_id not in self.authorized:
            raise AutomaticAccountingError("مدیر ثبت‌کننده دیگر مجاز نیست.")
        snapshot = await self.panels.edit_snapshot(schedule.panel_id)
        if any(value != _target(snapshot).get(key) for key, value in schedule.target.items() if key != "name"):
            raise AutomaticAccountingError("مقصد یا نسخهٔ پنل تغییر کرده است. برنامه را دوباره ثبت کنید.")
        price = snapshot.data.tariffs[schedule.tariff - 1]
        if not price:
            raise AutomaticAccountingError("تعرفهٔ انتخاب‌شده دیگر فعال نیست.")
        group = await self.groups.payment_destination(bot, schedule.actor_id, backups=schedule.source_key == "*")
        if group.chat_id != schedule.chat_id:
            raise AutomaticAccountingError("گروه مقصد تغییر کرده است.")
        return snapshot, price

    async def _arm(self, bot: Bot, schedule: AutomaticSchedule) -> None:
        snapshot, _ = await self._check_target(bot, schedule)
        counters = await self._counters(snapshot.panel, schedule.source_key)
        now = utc_now()
        if now > schedule.due_at + SETTLEMENT_GRACE:
            raise AutomaticAccountingError("مهلت ثبت نمونهٔ شروع این دوره گذشته است.")
        async with self.sessions.begin() as session:
            await session.execute(update(AutomaticSchedule).where(
                AutomaticSchedule.id == schedule.id, AutomaticSchedule.status == "arming",
                AutomaticSchedule.due_at == schedule.due_at,
            ).values(status="active", period_start=now, baseline=counters,
                     due_at=next_cutoff(schedule.due_at, schedule.rule, schedule.hours)))

    async def _claim(self, schedule: AutomaticSchedule, panel: Panel) -> AutomaticRun | None:
        assert schedule.period_start is not None
        tag = await PanelTags(self.sessions).for_source(panel, schedule.source_key)
        async with self.sessions.begin() as session:
            claimed = await session.execute(update(AutomaticSchedule).where(
                AutomaticSchedule.id == schedule.id, AutomaticSchedule.status == "active",
                AutomaticSchedule.due_at == schedule.due_at,
            ).values(status="running"))
            if not claimed.rowcount:
                return None
            run = AutomaticRun(
                schedule_id=schedule.id, due_at=schedule.due_at, period_start=schedule.period_start,
                chat_id=schedule.chat_id, tag_id=tag.id if tag else None, tag_name=tag.name if tag else None,
                status="running", reported=False,
                result={"panel": panel.name, "source": schedule.source_key, "tariff": schedule.tariff},
            )
            session.add(run)
        return run

    async def _prior_reset(self, schedule: AutomaticSchedule) -> bool:
        assert schedule.period_start is not None
        async with self.sessions() as session:
            payments = await session.scalars(select(Payment).where(
                Payment.created_at >= schedule.period_start - QUOTE_LIFETIME,
            ))
            for payment in payments:
                started = payment.progress.get("started_at")
                ended = payment.progress.get("completed_at") or payment.progress.get("finished_at") or started
                if not ended or datetime.fromisoformat(ended) > schedule.period_start:
                    identifiers = payment.progress.get("completed", [])
                    attempted = payment.progress.get("attempted")
                    if attempted:
                        identifiers = [*identifiers, attempted]
                    if any(panel == schedule.panel_id and schedule.source_key in ("*", source)
                           for panel, source in identifiers):
                        return True
        return False

    async def _settle(self, bot: Bot, schedule: AutomaticSchedule, run: AutomaticRun, snapshot: EditSnapshot, price: int) -> dict:
        if await self._prior_reset(schedule):
            raise AutomaticAccountingError("در این دوره شمارندهٔ این منبع خارج از برنامه ریست شده است.")
        panel = snapshot.panel
        raw = await self._counters(panel, schedule.source_key)
        if raw.keys() != schedule.baseline.keys() or any(raw[key] < value for key, value in schedule.baseline.items()):
            raise AutomaticAccountingError("شمارنده یا فهرست منابع از ابتدای دوره تغییر کرده است.")
        now = utc_now()
        deadline = schedule.due_at + SETTLEMENT_GRACE
        if now > deadline:
            raise AutomaticAccountingError("مهلت بستن دقیق این دوره گذشته است.")
        rate = (await PricingService(self.panels).profile(panel.id)).tariffs[schedule.tariff - 1]
        row = {
            "id": panel.id, "name": panel.name, "kind": panel.panel_type, "price": price,
            "created": panel.created_at.isoformat(), "updated": panel.updated_at.isoformat(), "counters": raw,
        }
        payment = Payment(
            id=secrets.token_hex(12), actor_id=schedule.actor_id, chat_id=schedule.chat_id, status="pending", created_at=now,
            payload={
                "rows": [row], "tariff": schedule.tariff, "tag_id": None, "tag_name": None,
                "measured_at": now.isoformat(),
                "automatic": {"baseline": schedule.baseline, "deadline": deadline.isoformat()},
            },
            progress={},
        )
        async with self.sessions.begin() as session:
            saved_run = await session.get(AutomaticRun, run.id)
            saved_run.result = {**saved_run.result, "payment_id": payment.id}
            session.add(payment)
        await self.payments.execute(bot, schedule.actor_id, payment.id, automatic=True)
        settled = await self.payments.get(payment.id)
        assert settled is not None and settled.status == "complete"
        (final,) = settled.progress["final_rows"]
        return {
            "bytes": final["period_bytes"], "counter_bytes": sum(final["counters"].values()),
            "price": price, "rate": rate.name,
            "measured_at": final["measured_at"], "reset_at": settled.progress["completed_at"],
            "next_baseline": dict.fromkeys(raw, 0), "payment_id": payment.id,
        }

    async def _finish(self, schedule: AutomaticSchedule, run: AutomaticRun, outcome: dict | None, error: str = "") -> None:
        async with self.sessions.begin() as session:
            saved = await session.get(AutomaticSchedule, schedule.id)
            journal = await session.get(AutomaticRun, run.id)
            if journal is None or journal.status != "running":
                return
            if outcome:
                journal.status = "complete"
                journal.result = {**journal.result, **outcome}
                if saved is not None:
                    saved.status = "active"
                    saved.period_start = datetime.fromisoformat(outcome["reset_at"])
                    saved.due_at = next_cutoff(schedule.due_at, schedule.rule, schedule.hours)
                    saved.baseline = outcome["next_baseline"]
            else:
                journal.status = "paused"
                journal.result = {**journal.result, "error": error}
                if saved is not None:
                    saved.status = "paused"

    async def _process(self, bot: Bot, schedule: AutomaticSchedule) -> None:
        run = None
        try:
            if schedule.status == "arming":
                if utc_now() > schedule.due_at + SETTLEMENT_GRACE:
                    raise AutomaticAccountingError("ربات در زمان ثبت نمونهٔ شروع این دوره در دسترس نبود.")
                await self._arm(bot, schedule)
                return
            panel, _ = await self.panels.panel(schedule.panel_id)
            run = await self._claim(schedule, panel)
            if run is None:
                return
            if utc_now() > schedule.due_at + SETTLEMENT_GRACE:
                raise AutomaticAccountingError("ربات در زمان مقرر به این دوره نرسید.")
            snapshot, price = await self._check_target(bot, schedule)
            await self._finish(schedule, run, await self._settle(bot, schedule, run, snapshot, price))
        except (AutomaticAccountingError, PaymentError, GroupSetupError) as exc:
            detail = str(exc)
        except (PanelError, TelegramAPIError, PanelChanged, CredentialProtectionError):
            detail = "اتصال به پنل، حساب گروه یا ارسال پشتیبان ممکن نشد."
        else:
            return
        if run is not None:
            await self._finish(schedule, run, None, detail)
        elif await self.pause(schedule.id):
            await self.groups.error(f"برنامهٔ محاسبه اتوماتیک {schedule.id} متوقف شد. {detail}", deduplicate=False)

    async def recover_interrupted(self) -> None:
        async with self.sessions.begin() as session:
            await session.execute(update(AutomaticSchedule).where(AutomaticSchedule.status == "running").values(status="paused"))
            results = await session.scalars(select(AutomaticRun).where(AutomaticRun.status == "running"))
            for run in results:
                payment_id = run.result.get("payment_id")
                payment = await session.get(Payment, payment_id) if payment_id else None
                if payment is not None and payment.status in {"pending", "processing"}:
                    payment.status = "interrupted" if payment.status == "processing" else "expired"
                run.status = "paused"
                run.result = {**run.result, "error": "سرویس در جریان دوره متوقف شد. نتیجهٔ ریست نیاز به بررسی دارد."}

    @staticmethod
    def _summary(run: AutomaticRun) -> str:
        data = run.result
        source = f" · ادمین {data['source']}" if data["source"] != "*" else ""
        window = f"{accounting_time(run.period_start, seconds=True)} تا {accounting_time(run.due_at)}"
        title = report_section(f"{report_label(data['panel'])}{source}")
        if run.status != "complete":
            return f"{title}\nبازهٔ تهران • {window}\n⚠️ برنامه متوقف شد.\n{data['error']}"
        raw_counter = ""
        if data.get("counter_bytes", data["bytes"]) != data["bytes"]:
            raw_counter = f"\nشمارندهٔ پنل پیش از ریست: {format_bytes(data['counter_bytes'])}"
        return (
            f"{title}\nبازهٔ تهران • {window}\n"
            f"مصرف دوره • {format_bytes(data['bytes'])}\n"
            f"هزینهٔ دوره • {format_tomans(_amount(data))} · {report_label(data['rate'])}\n"
            f"زمان خواندن • {accounting_time(datetime.fromisoformat(data['measured_at']), seconds=True)}\n"
            f"✅ ریست تأیید شد."
            f"{raw_counter}"
        )

    @staticmethod
    def _checklist_body(name: str, due_at: datetime, items: list[AutomaticRun], total: Decimal) -> str:
        start = min(item.period_start for item in items)
        latest_start = max(item.period_start for item in items)
        body = (
            f"🏷 چک‌لیست پرداخت تگ «{name}»\n"
            f"بازهٔ تهران • {accounting_time(start, seconds=True)} تا {accounting_time(due_at)}"
        )
        if latest_start != start:
            body += f"\nآخرین شروع در این جمع {accounting_time(latest_start, seconds=True)} است."
        return f"{body}\n\n{report_section(f'هزینهٔ دوره • {format_tomans(total)}')}"

    async def _queue_reports(self) -> None:
        group = await self.groups.active_group()
        if group is None:
            return
        async with self.sessions.begin() as session:
            runs = list(await session.scalars(select(AutomaticRun).where(
                AutomaticRun.chat_id == group.chat_id, AutomaticRun.reported.is_(False),
                AutomaticRun.status != "running",
            ).order_by(AutomaticRun.due_at, AutomaticRun.id)))
            tags = defaultdict(list)
            for run in runs:
                enqueue(session, run.chat_id, "automatic", ["📊 محاسبه اتوماتیک", "", self._summary(run)])
                if run.tag_id is not None:
                    tags[(run.due_at, run.tag_id, run.tag_name)].append(run)
                run.reported = True
            for (end, tag_id, name), items in tags.items():
                successful = [item.result for item in items if item.status == "complete"]
                lines = [f"🏷 جمع تگ «{name}»\nموعد • {accounting_time(end)} تهران"]
                if successful:
                    with localcontext() as context:
                        context.prec = 100
                        total = sum((_amount(row) for row in successful), Decimal(0))
                    volume = format_bytes(sum(row["bytes"] for row in successful))
                    lines.extend(("", report_section("جمع این موعد"), f"جمع مصرف: {volume}",
                                  f"جمع هزینه: {format_tomans(total)}"))
                else:
                    lines.append("جمع مصرف و هزینه در دسترس نیست.")
                if len(successful) != len(items):
                    lines.append("⚠️ جمع فقط شامل دوره‌های تکمیل‌شده است.")
                else:
                    await enqueue_checklist(session, group.chat_id, tag_id, end, self._checklist_body(name, end, items, total))
                lines.extend(f"\n{self._summary(item)}" for item in items)
                enqueue(session, group.chat_id, "automatic", lines)

    async def tick(self, bot: Bot) -> None:
        async with self.sessions() as session:
            due = list(await session.scalars(select(AutomaticSchedule).where(
                AutomaticSchedule.status.in_(("active", "arming")), AutomaticSchedule.due_at <= utc_now(),
            ).order_by(AutomaticSchedule.due_at, AutomaticSchedule.id)))
        if any(schedule.status == "active" and utc_now() <= schedule.due_at + SETTLEMENT_GRACE for schedule in due):
            # Capture a coincident hourly or daily boundary before altering any counters.
            await self.groups.sample(utc_now())
        for schedule in due:
            await self._process(bot, schedule)
        await self._queue_reports()

    async def run(self, bot: Bot) -> None:
        while True:
            try:
                await self.tick(bot)
            except Exception:
                logger.warning("Automatic accounting cycle failed")
                try:
                    await self.recover_interrupted()
                except SQLAlchemyError:
                    logger.warning("Could not recover interrupted automatic settlements")
            await asyncio.sleep(10)
