import secrets
from contextlib import AsyncExitStack
from datetime import datetime, timedelta
from decimal import Decimal, localcontext

from aiogram import Bot
from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from app.database.models import Payment, TelegramReportGroup, utc_now
from app.panels.base import BasePanelAdapter
from app.services.group_reports import GroupReports, enqueue
from app.services.panel_manager import EditSnapshot, PanelManager
from app.services.panel_tags import PanelTags
from app.services.pricing import PricingInput, TariffCosts, calculate_charge, format_tomans
from app.services.report_layout import report_entities, report_label, report_pages, report_section
from app.services.traffic_service import format_bytes

QUOTE_LIFETIME = timedelta(minutes=20)
MAX_PAYMENT_PANELS = 30


class PaymentError(Exception):
    pass


def pending(payment: Payment | None, actor: int, *, automatic: bool = False) -> bool:
    return bool(payment and payment.actor_id == actor and payment.status == "pending"
                and bool(payment.payload.get("automatic")) == automatic
                and utc_now() - payment.created_at <= QUOTE_LIFETIME)


def _payment_lines(payment: Payment, rows: list[dict], title: str) -> list[str]:
    with localcontext() as context:
        context.prec = 70
        total = Decimal(0)
        lines = [f"💳 {title}\nشناسه • {payment.id}"]
        if payment.payload["tag_name"]:
            lines.append(f"تگ گزارش: {payment.payload['tag_name']}")
        for row in rows:
            used = sum(row["counters"].values())
            amount = calculate_charge(used, row["price"])
            total += amount
            name = report_label(row["name"])
            lines.extend(("", report_section(name), f"مصرف و هزینه • {format_bytes(used)} — {format_tomans(amount)}"))
            if row["kind"] == "pasarguard":
                names = row.get("admin_names", {})
                for admin_id, volume in row["counters"].items():
                    name = report_label(names.get(admin_id, admin_id))
                    charge = calculate_charge(volume, row["price"])
                    lines.append(f"  ◦ ادمین {name} — {format_bytes(volume)} — {format_tomans(charge)}")
        lines.extend(("", report_section(f"مجموع تعرفهٔ {payment.payload['tariff']} — {format_tomans(total)}")))
        return lines


class PaymentService:
    def __init__(self, panels: PanelManager, groups: GroupReports) -> None:
        self.panels, self.groups = panels, groups
        self.sessions = panels.sessions

    async def get(self, payment_id: str) -> Payment | None:
        async with self.sessions() as session:
            return await session.get(Payment, payment_id)

    async def recover_interrupted(self) -> None:
        group = await self.groups.active_group()
        async with self.sessions.begin() as session:
            interrupted = await session.scalars(select(Payment).where(Payment.status == "processing"))
            for payment in interrupted:
                payment.status = "interrupted"
                if (group is not None and group.chat_id == payment.chat_id and "payments" in group.topics
                        and not payment.payload.get("automatic")):
                    enqueue(session, group.chat_id, "payments", [
                        f"پرداخت {payment.id} با توقف سرویس قطع شد.",
                        "نتیجهٔ ثبت‌شدهٔ ریست‌ها را بررسی کنید. عملیات خودکار تکرار نمی‌شود.",
                    ])

    @staticmethod
    def _targets(rows: list[dict]) -> set[tuple[int, str]]:
        return {
            (row["id"], target)
            for row in rows
            for target in (row["counters"] if row["kind"] == "pasarguard" else ("*",))
        }

    async def _validate_tag(self, tag_id: int, rows: list[dict]) -> None:
        members = {panel.id: sources for panel, sources in await PanelTags(self.sessions).members(tag_id)}
        if members.keys() != {row["id"] for row in rows} or any(
            row["kind"] == "pasarguard" and members[row["id"]] != frozenset(row["counters"])
            for row in rows
        ):
            raise PaymentError("پنل‌ها یا ادمین‌های این تگ تغییر کرده‌اند. گزارش تازه بگیرید.")

    async def publish(self, bot: Bot, actor: int, source: PricingInput, quote: TariffCosts) -> str:
        if utc_now() - source.measured_at > QUOTE_LIFETIME:
            raise PaymentError("گزارش قدیمی است. مصرف را دوباره بخوانید.")
        if quote.incomplete or not 1 <= len(quote.lines) <= MAX_PAYMENT_PANELS or quote.total is None:
            raise PaymentError("برای پرداخت، مصرف و تعرفهٔ همهٔ پنل‌ها باید معتبر باشد.")
        rows = []
        origins = set()
        for line in quote.lines:
            reading = line.reading
            panel = reading.panel
            if (not reading.counters or (panel.panel_type == "sanaei" and "-alltags-" in reading.counters)
                    or panel.panel_type not in {"sanaei", "pasarguard"}):
                raise PaymentError("منابع دقیق یکی از پنل‌ها برای پرداخت مشخص نیست.")
            if panel.panel_type == "pasarguard" and source.tag_id is None and len(reading.counters) != 1:
                raise PaymentError(f"برای پنل «{panel.name}» فقط یک ادمین را در گزارش انتخاب کنید.")
            if panel.base_url in origins:
                raise PaymentError("یک مقصد بیش از یک بار در گزارش ثبت شده است.")
            origins.add(panel.base_url)
            assert line.tariff is not None and line.tariff.price is not None
            rows.append({
                "id": panel.id, "name": panel.name, "kind": panel.panel_type, "price": line.tariff.price,
                "created": panel.created_at.isoformat(), "updated": panel.updated_at.isoformat(),
                "counters": reading.counters, "admin_names": reading.admin_names or {},
            })
        if source.tag_id is not None:
            await self._validate_tag(source.tag_id, rows)
        backups = any(row["kind"] == "sanaei" for row in rows)
        group = await self.groups.payment_destination(bot, actor, backups=backups)
        username = (await bot.me()).username
        if not username:
            raise PaymentError("نام کاربری ربات برای ایجاد دکمهٔ پرداخت پیدا نشد.")
        payment = Payment(
            id=secrets.token_hex(12), actor_id=actor, chat_id=group.chat_id, status="pending",
            payload={"rows": rows, "tariff": quote.number, "tag_id": source.tag_id, "tag_name": source.tag_name,
                     "measured_at": source.measured_at.isoformat()},
            progress={},
        )
        async with self.sessions.begin() as session:
            targets = self._targets(rows)
            recent = await session.scalars(select(Payment).where(
                Payment.status == "processing",
                Payment.created_at >= source.measured_at - QUOTE_LIFETIME,
            ))
            if any(targets & self._targets(item.payload["rows"]) for item in recent):
                raise PaymentError("برای یکی از این پنل‌ها پرداخت در حال اجراست. دوباره گزارش بگیرید.")
            session.add(payment)
        button = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
            text="پرداخت", url=f"https://t.me/{username}?start=pay_{payment.id}",
        )]])
        try:
            await self._publish_lines(bot, group, _payment_lines(payment, rows, "پیش‌فاکتور پرداخت"), button)
        except Exception:
            await self._record(payment, "failed")
            raise
        return payment.id

    @staticmethod
    async def _publish_lines(
        bot: Bot, group: TelegramReportGroup, lines: list[str], keyboard: InlineKeyboardMarkup | None = None,
    ) -> Message:
        *earlier, last = report_pages(lines)
        for text in earlier:
            await bot.send_message(
                group.chat_id, text, message_thread_id=group.topics["payments"], entities=report_entities(text),
            )
        return await bot.send_message(
            group.chat_id, last, message_thread_id=group.topics["payments"], reply_markup=keyboard,
            entities=report_entities(last),
        )

    async def _claim(self, payment: Payment) -> None:
        try:
            async with self.sessions.begin() as session:
                result = await session.execute(update(Payment).where(
                    Payment.id == payment.id, Payment.status == "pending",
                    Payment.created_at >= utc_now() - QUOTE_LIFETIME,
                ).values(status="processing"))
                if not result.rowcount:
                    raise PaymentError("این پرداخت منقضی شده یا قبلاً تأیید شده است.")
                targets = self._targets(payment.payload["rows"])
                measured = datetime.fromisoformat(payment.payload["measured_at"])
                other = await session.scalars(select(Payment).where(
                    Payment.id != payment.id, Payment.created_at >= measured - QUOTE_LIFETIME,
                ))
                for item in other:
                    if not targets & self._targets(item.payload["rows"]):
                        continue
                    if item.status == "pending":
                        item.status = "expired"
                    started = item.progress.get("started_at")
                    if (started and datetime.fromisoformat(started) >= measured
                            and (item.progress.get("completed") or item.progress.get("attempted"))):
                        raise PaymentError("پس از تهیهٔ گزارش، یکی از این شمارنده‌ها در پرداخت دیگری تغییر کرده است.")
                payment.progress = {**payment.progress, "started_at": utc_now().isoformat()}
                await session.execute(update(Payment).where(Payment.id == payment.id).values(progress=payment.progress))
        except IntegrityError:
            raise PaymentError("پرداخت دیگری در حال اجراست.") from None

    async def _record(self, payment: Payment, status: str, **progress) -> None:
        payment.progress = {**payment.progress, **progress}
        async with self.sessions.begin() as session:
            await session.execute(update(Payment).where(Payment.id == payment.id).values(
                status=status, progress=payment.progress,
            ))

    async def _current_snapshot(self, row: dict, tariff: int) -> EditSnapshot:
        snapshot = await self.panels.edit_snapshot(row["id"])
        panel = snapshot.panel
        if (row["created"], row["updated"], row["price"]) != (
            panel.created_at.isoformat(), panel.updated_at.isoformat(), snapshot.data.tariffs[tariff - 1],
        ):
            raise PaymentError(f"تنظیمات پنل «{row['name']}» تغییر کرده است. گزارش تازه بگیرید.")
        return snapshot

    async def _refresh(self, row: dict, adapter: BasePanelAdapter, *, all_outbounds: bool = False) -> dict:
        if row["kind"] == "sanaei":
            available = {sample.tag: sample.total_bytes for sample in await adapter.get_outbound_traffic()}
            if all_outbounds and available.keys() != row["counters"].keys():
                raise PaymentError("فهرست اوت‌باندها هنگام بستن دوره تغییر کرد.")
        else:
            report = await adapter.get_admin_traffic(tuple(int(key) for key in row["counters"]))
            available = {str(sample.admin.id): sample.used_bytes for sample in report.samples}
        counters = {}
        for identifier, original in row["counters"].items():
            current = available.get(identifier)
            if current is None or current < original:
                raise PaymentError(f"شمارندهٔ پنل «{row['name']}» تغییر کرده یا در دسترس نیست.")
            counters[identifier] = current
        return {**row, "counters": counters}

    async def execute(self, bot: Bot, actor: int, payment_id: str, *, automatic: bool = False) -> str:
        payment = await self.get(payment_id)
        if not pending(payment, actor, automatic=automatic):
            raise PaymentError("این درخواست معتبر نیست یا زمان آن تمام شده است.")
        assert payment is not None
        rows = payment.payload["rows"]
        group = await self.groups.payment_destination(bot, actor, backups=any(row["kind"] == "sanaei" for row in rows))
        if group.chat_id != payment.chat_id:
            raise PaymentError("گروه مقصد تغییر کرده است. گزارش تازه بگیرید.")
        await self._claim(payment)
        tariff = payment.payload["tariff"]
        schedule = payment.payload.get("automatic")
        deadline = datetime.fromisoformat(schedule["deadline"]) if schedule else None
        completed = []
        attempted = None
        try:
            tag_id = payment.payload["tag_id"]
            if tag_id is not None:
                await self._validate_tag(tag_id, rows)
            async with AsyncExitStack() as stack:
                adapters = []
                for row in rows:
                    snapshot = await self._current_snapshot(row, tariff)
                    adapter = await stack.enter_async_context(self.panels.make_adapter(snapshot.data.connection))
                    async with self.panels.check_slots:
                        await adapter.authenticate()
                    adapters.append(adapter)
                for row, adapter in zip(rows, adapters, strict=True):
                    if row["kind"] == "sanaei":
                        async with self.panels.check_slots:
                            data, extension = await adapter.download_backup()
                        caption = f"📎 پشتیبان پیش از پرداخت\nپنل • {report_label(row['name'])}\nشناسه • {payment.id}"
                        await bot.send_document(
                            group.chat_id,
                            BufferedInputFile(data, filename=f"panel-{row['id']}-{payment.id}.{extension}"),
                            caption=caption, caption_entities=report_entities(caption),
                            message_thread_id=group.topics["backup"],
                        )
                fresh = []
                for row, adapter in zip(rows, adapters, strict=True):
                    async with self.panels.check_slots:
                        fresh.append(await self._refresh(row, adapter, all_outbounds=automatic))
                if schedule:
                    for row in fresh:
                        baseline = schedule["baseline"]
                        if baseline.keys() != row["counters"].keys() or any(
                            amount < baseline[key] for key, amount in row["counters"].items()
                        ):
                            raise PaymentError("شمارنده یا اوت‌باندهای انتخاب‌شده از ابتدای دوره تغییر کرده‌اند.")
                        row["period_bytes"] = sum(amount - baseline[key] for key, amount in row["counters"].items())
                        row["measured_at"] = utc_now().isoformat()
                for row in fresh:
                    await self._current_snapshot(row, tariff)
                await self._record(payment, "processing", final_rows=fresh)
                if not automatic:
                    await self._publish_lines(bot, group, _payment_lines(payment, fresh, "پرداخت آمادهٔ صفرسازی"))
                for row, adapter in zip(fresh, adapters, strict=True):
                    await self._current_snapshot(row, tariff)
                    for identifier in row["counters"]:
                        if tag_id is not None:
                            await self._validate_tag(tag_id, fresh)
                        if deadline is not None and utc_now() > deadline:
                            raise PaymentError("مهلت بستن دقیق این دوره گذشته است.")
                        active = await self.groups.active_group()
                        if active is None or active.chat_id != group.chat_id:
                            raise PaymentError("اتصال گروه در جریان پرداخت تغییر کرد.")
                        attempted = [row["id"], identifier]
                        await self._record(payment, "processing", attempted=attempted, completed=completed)
                        async with self.panels.check_slots:
                            await adapter.reset_payment_counter(identifier)
                        completed = [*completed, attempted]
                        attempted = None
                        await self._record(payment, "processing", attempted=None, completed=completed)
        except Exception as exc:
            uncertain = attempted is not None or bool(completed)
            status = "partial" if uncertain else "failed"
            await self._record(payment, status, attempted=attempted, completed=completed, finished_at=utc_now().isoformat())
            detail = (str(exc) if isinstance(exc, PaymentError) else "دریافت پشتیبان، ارسال تلگرام یا پاسخ پنل ناموفق بود.")
            summary = (
                f"پرداخت {payment.id} متوقف شد. {detail}\n"
                f"ریست تأییدشده: {len(completed)}. "
                + ("نتیجهٔ آخرین درخواست قطعی نیست و خودکار تکرار نمی‌شود." if attempted else "")
            )
            await self.groups.error(summary, deduplicate=False)
            try:
                if not automatic:
                    await self._publish_lines(bot, group, [summary])
            except Exception:
                pass
            raise PaymentError(summary) from None
        await self._record(payment, "complete", completed=completed, attempted=None, completed_at=utc_now().isoformat())
        summary = f"✅ پرداخت {payment.id} ثبت شد.\n\n{len(completed)} شمارندهٔ انتخاب‌شده صفر شد."
        await self.groups.audit(actor, f"پرداخت {payment.id} را ثبت کرد")
        try:
            if not automatic:
                await self._publish_lines(bot, group, [summary])
        except Exception:
            await self.groups.error(f"اعلام نتیجهٔ پرداخت {payment.id} در تاپیک پرداختی‌ها ممکن نشد.")
        return summary
