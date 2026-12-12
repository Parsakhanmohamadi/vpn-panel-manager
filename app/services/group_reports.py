import asyncio
import logging
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from time import monotonic
from zoneinfo import ZoneInfo

from aiogram import Bot
from aiogram.enums import ChatMemberStatus, ChatType
from aiogram.exceptions import (
    TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramNetworkError, TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.types import LinkPreviewOptions
from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import (
    AutomaticSchedule, BotSetting, Payment, PaymentChecklist, TelegramReportGroup, TelegramReportMessage, utc_now,
)
from app.keyboards.payment_checklist import checklist_button
from app.services.group_traffic import (
    HOURS_PER_SLOT, INTERVAL, CounterSample, collect_samples, daily_cost, daily_rates, daily_volume, hourly_pasarguard, interval_bytes,
    record_interval,
    record_pasarguard_interval,
)
from app.services.monitoring_settings import DEFAULT_HOURLY_REPORT_HOURS
from app.services.panel_manager import PanelManager
from app.services.pricing import PricingService
from app.services.report_layout import report_entities, report_label, report_pages, report_section
from app.services.traffic_service import format_bytes

TOPICS = {
    "hourly": "گزارش ساعتی",
    "daily": "گزارش روزانه",
    "backup": "بکاپ",
    "errors": "گزارش خطاها",
    "changes": "گزارش تغییرات",
    "finance": "حساب و کتاب",
    "payments": "پرداختی‌ها",
    "automatic": "محاسبه اتوماتیک",
    "checklist": "چک لیست پرداختی ها",
}
REPORT_TIMEZONE = ZoneInfo("Asia/Tehran")
SAMPLE_GRACE = timedelta(minutes=2)
PREVIEW = LinkPreviewOptions(is_disabled=True)
logger = logging.getLogger(__name__)


class GroupSetupError(Exception):
    pass


def report_boundary(now: datetime, hours: int) -> datetime:
    local = now.astimezone(REPORT_TIMEZONE)
    anchor = datetime(2026, 1, 1, tzinfo=REPORT_TIMEZONE)
    interval = timedelta(hours=hours)
    return local - (local - anchor) % interval


def _due(boundary: datetime, saved: dict, now: datetime) -> bool:
    if "boundary" not in saved:
        return now - boundary <= SAMPLE_GRACE
    return boundary > datetime.fromisoformat(saved["boundary"])


def _previous_snapshots(boundary: datetime, interval: timedelta, saved: dict, timely: bool) -> dict:
    if timely and "boundary" in saved and boundary - datetime.fromisoformat(saved["boundary"]) == interval:
        return saved["snapshots"]
    return {}


def enqueue(session: AsyncSession, chat_id: int, topic: str, lines: list[str]) -> None:
    for body in report_pages(lines):
        session.add(TelegramReportMessage(chat_id=chat_id, topic=topic, body=body))


async def enqueue_checklist(
    session: AsyncSession, chat_id: int, tag_id: int, due_at: datetime, body: str,
) -> None:
    statement = insert(PaymentChecklist).values(chat_id=chat_id, tag_id=tag_id, due_at=due_at, body=body)
    entry_id = await session.scalar(statement.on_conflict_do_nothing(
        index_elements=[PaymentChecklist.chat_id, PaymentChecklist.tag_id, PaymentChecklist.due_at],
    ).returning(PaymentChecklist.id))
    if entry_id is not None:
        session.add(TelegramReportMessage(
            chat_id=chat_id, topic="checklist", body=f"{body}\n\nآیا پرداخت شد؟", checklist_id=entry_id,
        ))


class GroupReports:
    def __init__(self, panels: PanelManager) -> None:
        self.panels = panels
        self.sessions = panels.sessions
        self._lock = asyncio.Lock()
        self._sampling = asyncio.Lock()
        self._generation = 0
        self._last_errors: dict[str, float] = {}

    async def active_group(self) -> TelegramReportGroup | None:
        async with self.sessions() as session:
            return await session.scalar(select(TelegramReportGroup).where(TelegramReportGroup.active.is_(True)))

    @staticmethod
    async def _authorize(bot: Bot, chat_id: int, actor: int):
        chat = await bot.get_chat(chat_id)
        if chat.type != ChatType.SUPERGROUP or not chat.is_forum:
            raise GroupSetupError("گروه باید سوپرگروه باشد و قابلیت تاپیک در آن فعال باشد.")
        membership = await bot.get_chat_member(chat_id, bot.id)
        if membership.status != ChatMemberStatus.CREATOR and (
            membership.status != ChatMemberStatus.ADMINISTRATOR or not membership.can_manage_topics
        ):
            raise GroupSetupError("ربات را مدیر گروه کن و مجوز مدیریت تاپیک‌ها را به آن بده.")
        administrator = await bot.get_chat_member(chat_id, actor)
        if administrator.status not in {ChatMemberStatus.CREATOR, ChatMemberStatus.ADMINISTRATOR}:
            raise GroupSetupError("حساب تلگرام شما باید مدیر همان گروه باشد.")
        return chat

    async def connect(self, bot: Bot, chat_id: int, actor: int) -> None:
        async with self._lock:
            active = await self.active_group()
            if active is not None:
                if active.chat_id == chat_id:
                    return
                raise GroupSetupError("ابتدا اتصال گروه فعلی را قطع کنید.")
            await self._authorize(bot, chat_id, actor)
            async with self.sessions.begin() as session:
                group = await session.get(TelegramReportGroup, chat_id)
                if group is None:
                    group = TelegramReportGroup(chat_id=chat_id, active=False, topics={}, checkpoint={})
                    session.add(group)
            await self._ensure_topics(bot, group)
            async with self.sessions.begin() as session:
                group = await session.get(TelegramReportGroup, chat_id)
                group.active, group.checkpoint = True, {}
                enqueue(session, chat_id, "changes", ["📝 گزارش تغییرات", "", f"مدیر {actor} — گزارش‌های گروه را فعال کرد."])
            self._generation += 1
            self._last_errors.clear()

    async def _ensure_topics(self, bot: Bot, group: TelegramReportGroup) -> None:
        for key, name in TOPICS.items():
            if key not in group.topics:
                thread = await bot.create_forum_topic(group.chat_id, name)
                topics = {**group.topics, key: thread.message_thread_id}
                async with self.sessions.begin() as session:
                    saved = await session.get(TelegramReportGroup, group.chat_id)
                    saved.topics = topics
                group.topics = topics

    async def payment_destination(self, bot: Bot, actor: int, *, backups: bool) -> TelegramReportGroup:
        async with self._lock:
            group = await self.active_group()
            if group is None:
                raise GroupSetupError("ابتدا گروه تلگرامی را به ربات وصل کنید.")
            chat = await self._authorize(bot, group.chat_id, actor)
            if backups and (getattr(chat, "username", None) or getattr(chat, "active_usernames", None)):
                raise GroupSetupError("ارسال فایل پشتیبان ثنایی فقط به گروه خصوصی انجام می‌شود.")
            await self._ensure_topics(bot, group)
            return group

    async def confirm_checklist(
        self, bot: Bot, chat_id: int, thread_id: int | None, message_id: int, entry_id: int, actor: int,
    ) -> PaymentChecklist:
        async with self._lock:
            group = await self.active_group()
            if group is None or group.chat_id != chat_id or thread_id is None or group.topics.get("checklist") != thread_id:
                raise GroupSetupError("این چک‌لیست در تاپیک فعال گروه در دسترس نیست.")
            membership = await bot.get_chat_member(chat_id, actor)
            if membership.status not in {ChatMemberStatus.CREATOR, ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.MEMBER} and (
                membership.status != ChatMemberStatus.RESTRICTED or not membership.is_member
            ):
                raise GroupSetupError("ثبت پرداخت برای اعضای فعلی گروه در دسترس است.")
            async with self.sessions.begin() as session:
                entry = await session.get(PaymentChecklist, entry_id)
                if entry is None or entry.chat_id != chat_id or entry.message_id != message_id:
                    raise GroupSetupError("پیام چک‌لیست معتبر نیست.")
                result = await session.execute(update(PaymentChecklist).where(
                    PaymentChecklist.id == entry_id, PaymentChecklist.paid_at.is_(None),
                ).values(paid_at=utc_now(), paid_by=actor))
                if result.rowcount:
                    enqueue(session, chat_id, "changes", ["📝 گزارش تغییرات", "", f"عضو {actor} — پرداخت چک‌لیست {entry_id} را ثبت کرد."])
                return entry

    async def disconnect(self, bot: Bot, chat_id: int, actor: int) -> bool:
        async with self._lock:
            group = await self.active_group()
            if group is None or group.chat_id != chat_id:
                return False
            async with self.sessions.begin() as session:
                saved = await session.get(TelegramReportGroup, chat_id)
                saved.active, saved.checkpoint = False, {}
                await session.execute(update(Payment).where(
                    Payment.chat_id == chat_id, Payment.status == "pending",
                ).values(status="expired"))
                await session.execute(update(AutomaticSchedule).where(
                    AutomaticSchedule.chat_id == chat_id, AutomaticSchedule.status.in_(("active", "arming")),
                ).values(status="paused"))
                await session.execute(delete(TelegramReportMessage).where(TelegramReportMessage.chat_id == chat_id))
            self._generation += 1
            try:
                await self._send(bot, group, "changes", f"📝 گزارش تغییرات\n\nمدیر {actor} — ارسال گزارش به این گروه را قطع کرد.")
            except TelegramAPIError:
                logger.warning("Unable to deliver the Telegram group disconnection event")
            return True

    async def _event(self, topic: str, lines: list[str]) -> bool:
        async with self._lock, self.sessions.begin() as session:
            group = await session.scalar(select(TelegramReportGroup).where(TelegramReportGroup.active.is_(True)))
            if group is None:
                return False
            enqueue(session, group.chat_id, topic, lines)
            return True

    async def audit(self, actor: int, operation: str, panel_id: int | None = None) -> None:
        target = f" — پنل {panel_id}" if panel_id is not None else ""
        timestamp = datetime.now(REPORT_TIMEZONE).strftime("%Y-%m-%d %H:%M")
        try:
            await self._event("changes", ["📝 گزارش تغییرات", f"زمان • {timestamp} تهران", "", f"مدیر {actor} — {operation}{target}"])
        except SQLAlchemyError:
            logger.warning("Unable to queue a Telegram audit message")

    async def error(self, description: str, *, deduplicate: bool = True) -> None:
        now = monotonic()
        if deduplicate and self._last_errors.get(description, now - 900) > now - 900:
            return
        try:
            time_text = datetime.now(REPORT_TIMEZONE).strftime("%Y-%m-%d %H:%M")
            queued = await self._event("errors", ["⚠️ گزارش خطاها", f"زمان • {time_text} تهران", "", description])
        except SQLAlchemyError:
            logger.warning("Unable to queue a Telegram error message")
        else:
            if queued and deduplicate:
                self._last_errors = {key: value for key, value in self._last_errors.items() if value > now - 900}
                if len(self._last_errors) < 512:
                    self._last_errors[description] = now

    @staticmethod
    async def _send(bot: Bot, group: TelegramReportGroup, topic: str, body: str) -> None:
        await bot.send_message(
            group.chat_id, body, message_thread_id=group.topics[topic],
            link_preview_options=PREVIEW, entities=report_entities(body),
        )

    async def deliver(self, bot: Bot) -> None:
        generation = self._generation
        group = await self.active_group()
        if group is None:
            return
        if TOPICS.keys() - group.topics.keys():
            async with self._lock:
                current = await self.active_group()
                if current is None or group.chat_id != current.chat_id or generation != self._generation:
                    return
                try:
                    await self._ensure_topics(bot, current)
                except TelegramAPIError:
                    logger.warning("Unable to provision a new Telegram report topic")
                group = current
        async with self.sessions() as session:
            queue = TelegramReportMessage
            ranks = select(
                queue.id, func.row_number().over(partition_by=queue.topic, order_by=queue.id).label("rank"),
            ).where(queue.chat_id == group.chat_id, queue.topic.in_(tuple(TOPICS))).subquery()
            messages = list(await session.scalars(
                select(queue).join(ranks, ranks.c.id == queue.id).where(ranks.c.rank <= 6).order_by(queue.id)
            ))
        blocked = set()
        for item in messages:
            if item.topic in blocked or item.topic not in group.topics:
                continue
            async with self._lock:
                if generation != self._generation:
                    return
                try:
                    if item.checklist_id is None:
                        await self._send(bot, group, item.topic, item.body)
                    else:
                        message = await bot.send_message(
                            group.chat_id, item.body, message_thread_id=group.topics[item.topic],
                            reply_markup=checklist_button(item.checklist_id), entities=report_entities(item.body),
                        )
                except TelegramBadRequest as exc:
                    if "thread not found" in exc.message.lower():
                        await self._replace_topic(bot, group, item.topic)
                    blocked.add(item.topic)
                    continue
                except (TelegramForbiddenError, TelegramNetworkError, TelegramRetryAfter, TelegramServerError):
                    raise
                except TelegramAPIError:
                    blocked.add(item.topic)
                    continue
                async with self.sessions.begin() as session:
                    if item.checklist_id is not None:
                        await session.execute(update(PaymentChecklist).where(
                            PaymentChecklist.id == item.checklist_id,
                        ).values(message_id=message.message_id))
                    await session.execute(delete(TelegramReportMessage).where(TelegramReportMessage.id == item.id))

    async def _replace_topic(self, bot: Bot, group: TelegramReportGroup, topic: str) -> None:
        try:
            thread = await bot.create_forum_topic(group.chat_id, TOPICS[topic])
        except TelegramRetryAfter:
            raise
        except TelegramAPIError:
            logger.warning("Unable to recreate a missing Telegram report topic")
        else:
            group.topics = {**group.topics, topic: thread.message_thread_id}
            async with self.sessions.begin() as session:
                saved = await session.get(TelegramReportGroup, group.chat_id)
                saved.topics = group.topics

    async def hourly_report_hours(self) -> int:
        async with self.sessions() as session:
            hours = await session.scalar(select(BotSetting.hourly_report_hours).where(BotSetting.id == 1))
        return hours if hours is not None else DEFAULT_HOURLY_REPORT_HOURS

    async def sample(self, now: datetime | None = None) -> None:
        async with self._sampling:
            await self._sample(now)

    async def _sample(self, now: datetime | None) -> None:
        generation = self._generation
        group = await self.active_group()
        if group is None:
            return
        hours = await self.hourly_report_hours()
        now = now or datetime.now(UTC)
        daily_boundary = report_boundary(now, HOURS_PER_SLOT)
        hourly_boundary = report_boundary(now, hours)
        previous = group.checkpoint
        hourly = previous.get("hourly")
        if hourly is None:
            hourly = previous if hours == DEFAULT_HOURLY_REPORT_HOURS else {}
        elif hourly.get("hours") != hours:
            hourly = {}
        daily_due = _due(daily_boundary, previous, now)
        hourly_due = _due(hourly_boundary, hourly, now)
        if not daily_due and not hourly_due:
            return

        started = monotonic()
        samples = await collect_samples(self.panels)
        captured_at = now + timedelta(seconds=monotonic() - started)
        snapshots = {sample.key: sample.checkpoint() for sample in samples}
        checkpoint = dict(previous)
        pending: list[tuple[str, list[str]]] = []
        if daily_due:
            await self._append_daily(daily_boundary, captured_at, previous, checkpoint, snapshots, samples, pending)
        if hourly_due:
            self._append_hourly(hourly_boundary, hours, captured_at, hourly, checkpoint, snapshots, samples, pending)

        boundary = max(at for at, due in ((daily_boundary, daily_due), (hourly_boundary, hourly_due)) if due)
        for sample in samples:
            if sample.issue:
                pending.append(("errors", [
                    "⚠️ گزارش خطاها", f"زمان • {boundary:%Y-%m-%d %H:%M} تهران", "",
                    f"{report_label(sample.panel.name)} — {sample.issue}",
                ]))

        async with self._lock, self.sessions.begin() as session:
            current = await session.get(TelegramReportGroup, group.chat_id)
            if generation != self._generation or current is None or not current.active or current.checkpoint != previous:
                return
            current.checkpoint = checkpoint
            for topic, lines in pending:
                enqueue(session, group.chat_id, topic, lines)

    async def _append_daily(
        self, boundary: datetime, captured_at: datetime, previous: dict, checkpoint: dict,
        snapshots: dict, samples: list[CounterSample], pending: list[tuple[str, list[str]]],
    ) -> None:
        daily = deepcopy(previous.get("daily", {}))
        old_day = previous.get("day")
        closing_day = (boundary - timedelta(seconds=1)).date().isoformat()
        timely = captured_at - boundary <= SAMPLE_GRACE
        before = _previous_snapshots(boundary, INTERVAL, previous, timely)
        pricing = PricingService(self.panels)

        async def close_day(day: str) -> None:
            for sample in samples:
                row = daily.get(sample.key)
                if sample.panel.panel_type == "pasarguard" and row is not None and "admins" not in row:
                    record_pasarguard_interval(daily, sample, previous=None)
            rated = await daily_rates(daily, samples, pricing)
            pending.extend(("daily", lines) for lines in daily_volume(day, daily, rated))
            pending.append(("finance", daily_cost(day, daily, rated)))

        if old_day and old_day != closing_day:
            await close_day(old_day)
            daily = {}
        for sample in samples:
            previous_sample = before.get(sample.key)
            if sample.panel.panel_type == "pasarguard":
                record_pasarguard_interval(daily, sample, previous_sample)
                continue
            used = interval_bytes(previous_sample, snapshots[sample.key])
            record_interval(daily, sample.key, sample.panel.name, used)
            if not sample.issue and used is None and previous_sample and previous_sample.get("counters"):
                pending.append(("errors", [
                    "⚠️ گزارش خطاها",
                    f"زمان • {boundary:%Y-%m-%d %H:%M} تهران",
                    "",
                    f"{report_label(sample.panel.name)} — شمارنده یا مجموعهٔ منابع بین دو نمونه تغییر کرده است.",
                ]))
        if boundary.hour == 0:
            await close_day(closing_day)
            daily, closing_day = {}, None
        checkpoint.update(boundary=boundary.isoformat(), snapshots=snapshots if timely else {}, daily=daily, day=closing_day)

    @staticmethod
    def _append_hourly(
        boundary: datetime, hours: int, captured_at: datetime, previous: dict, checkpoint: dict,
        snapshots: dict, samples: list[CounterSample], pending: list[tuple[str, list[str]]],
    ) -> None:
        interval = timedelta(hours=hours)
        start = boundary - interval
        timely = captured_at - boundary <= SAMPLE_GRACE
        before = _previous_snapshots(boundary, interval, previous, timely)
        title = f"📊 گزارش ساعتی · {hours} ساعت"
        period = f"بازهٔ تهران • {start:%Y-%m-%d %H:%M} تا {boundary:%Y-%m-%d %H:%M}"
        window = []
        for sample in samples:
            previous_sample = before.get(sample.key)
            if sample.panel.panel_type == "pasarguard":
                pending.append(("hourly", hourly_pasarguard(title, period, sample, previous_sample)))
                continue
            used = interval_bytes(previous_sample, snapshots[sample.key])
            amount = "ناموجود" if used is None else format_bytes(used)
            window.append(f"• {report_label(sample.panel.name)} — {amount}")
        if window:
            window.insert(0, report_section("مصرف پنل‌های ثنایی"))
        if not timely:
            window.append("⚠️ نمونه‌برداری این بازه به‌موقع انجام نشد.")
        if not samples:
            window.append("پنلی برای گزارش وجود ندارد.")
        if window:
            pending.append(("hourly", [f"{title}\n{period}", "", *window]))
        checkpoint["hourly"] = {
            "hours": hours, "boundary": boundary.isoformat(), "snapshots": snapshots if timely else {},
        }

    async def _sample_periodically(self) -> None:
        while True:
            try:
                await self.sample()
            except Exception:
                logger.error("Unable to collect scheduled Telegram reports")
                await self.error("اجرای چرخهٔ جمع‌آوری گزارش‌های گروه ممکن نشد.")
            await asyncio.sleep(15)

    async def _deliver_periodically(self, bot: Bot) -> None:
        while True:
            delay = 15
            try:
                await self.deliver(bot)
            except TelegramRetryAfter as exc:
                delay = max(delay, exc.retry_after)
            except (TelegramAPIError, SQLAlchemyError):
                logger.warning("Unable to deliver queued Telegram group reports")
            await asyncio.sleep(delay)

    async def run(self, bot: Bot) -> None:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(self._sample_periodically())
            tasks.create_task(self._deliver_periodically(bot))
