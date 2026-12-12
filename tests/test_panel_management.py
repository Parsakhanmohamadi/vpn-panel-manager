import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from aiogram import Bot
from aiogram.methods import DeleteMessage, EditMessageReplyMarkup, EditMessageText, SendMessage
from aiogram.types import Message, Update, User
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.bot import create_dispatcher
from app.database.migrate import upgrade_database
from app.database.models import Tariff, TrafficSource
from app.database.repositories.panels import PanelCredentials
from app.database.session import make_engine
from app.panels.base import (
    AdminDirectory, AdminScope, AdminTraffic, AdminTrafficReport, AuthenticationFailed, OutboundTraffic,
    PanelAdmin, PanelHealth, PanelUnavailable, TrafficUnavailable, TwoFactorRequired,
)
from app.services.panel_manager import Connection, PanelChanged, PanelInput, PanelManager
from app.services.multi_panel_traffic import MultiPanelTrafficService, TrafficSelection
from app.services.pricing import PanelConsumption, PricingService
from app.services.security import CredentialCipher, initialize_key_file
from app.services.traffic_service import TrafficService

BOT_TOKEN = "123456:example-token-for-tests"


class MockAdapter:
    def __init__(self, base_url, password):
        self.base_url = base_url
        self.password = password

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        await self.close()

    async def close(self):
        return None

    async def authenticate(self, *, two_factor_code=None):
        if "offline" in self.base_url:
            raise PanelUnavailable("پنل در دسترس نیست.")
        if self.password == SecretStr("invalid"):
            raise AuthenticationFailed("اطلاعات ورود رد شد.")
        if "two-factor" in self.base_url and two_factor_code != SecretStr("123456"):
            raise TwoFactorRequired("کد ورود لازم است.")

    async def get_outbounds(self):
        return ("retained",)


@pytest_asyncio.fixture
async def manager(tmp_path):
    key = tmp_path / "key"
    initialize_key_file(key)
    db = tmp_path / "panels.sqlite3"
    await asyncio.to_thread(upgrade_database, db)
    engine = make_engine(db)
    try:
        yield PanelManager(
            async_sessionmaker(engine, expire_on_commit=False), CredentialCipher(key),
            adapter_factory=lambda _type, _version, url, _username, password, **kwargs: MockAdapter(url, password),
        )
    finally:
        await engine.dispose()


def draft(name="Germany", url="https://panel.example/custom/"):
    return PanelInput(
        name, Connection("sanaei", "2.9.4", url, PanelCredentials(SecretStr("example-user"), SecretStr("pw-example"))),
        (1200, 0, 0),
    )


async def seed(manager, value):
    checked = await manager.check(value.connection)
    return await manager.save(value, checked)


class TelegramFixture:
    def __init__(self, dispatcher, bot, user_id=101):
        self.dispatcher = dispatcher
        self.bot = bot
        self.user_id = user_id
        self.user = {"id": user_id, "first_name": "Test", "is_bot": False}
        self.sender = {"id": bot.id, "first_name": "Bot", "is_bot": True}
        self.update_id = 0
        self.screen = None
        self.events = []
        self.last = None

    def message(self, message_id, text, *, sender=None):
        return {
            "message_id": message_id, "date": 1700000000,
            "chat": {"id": self.user_id, "type": "private"}, "from": sender or self.user, "text": text,
        }

    async def send_request(self, _bot, method, **_kwargs):
        self.events.append(method)
        if isinstance(method, SendMessage):
            self.screen = 1000 + self.update_id * 100 + 50
            self.last = method
            return Message.model_validate(self.message(self.screen, method.text, sender=self.sender), context={"bot": self.bot})
        if isinstance(method, EditMessageText):
            self.last = method
        return True

    async def _feed(self, **payload):
        self.update_id += 1
        await self.dispatcher.feed_update(self.bot, Update.model_validate({"update_id": self.update_id, **payload}))

    async def text(self, value):
        await self._feed(message=self.message(1000 + (self.update_id + 1) * 100, value))

    def button(self, text):
        for row in self.last.reply_markup.inline_keyboard:
            for button in row:
                if button.text == text:
                    return button.callback_data
        raise AssertionError(f"Button missing: {text}")

    async def callback(self, data):
        await self._feed(callback_query={
            "id": f"query-{self.update_id}", "chat_instance": "chat", "from": self.user, "data": data,
            "message": self.message(self.screen, "Panel", sender=self.sender),
        })

    async def press(self, label):
        await self.callback(self.button(label))


@pytest_asyncio.fixture
async def telegram(manager, monkeypatch):
    async with Bot(BOT_TOKEN) as bot:
        telegram_fixture = TelegramFixture(create_dispatcher(frozenset({101}), panel_manager=manager), bot)
        monkeypatch.setattr(bot, "me", AsyncMock(return_value=User(id=bot.id, first_name="Bot", is_bot=True)))
        monkeypatch.setattr(bot.session, "make_request", telegram_fixture.send_request)
        yield telegram_fixture


@pytest.mark.asyncio
async def test_telegram_add_tests_2fa_then_saves_only_after_confirmation(telegram, manager):
    await telegram.text("/start")
    await telegram.press("➕ افزودن پنل")
    await telegram.press("ثنایی نسخهٔ ۲")
    await telegram.text("bad-address")
    assert "آدرس کامل" in telegram.last.text
    await telegram.text("https://two-factor.example/custom/")
    await telegram.text("example-user")
    await telegram.text("pw-example")
    await telegram.text("Germany")
    await telegram.text("۱۲۰۰")
    await telegram.press("رد کردن")
    await telegram.text("٠")
    assert "شش‌رقمی" in telegram.last.text
    await telegram.text("۱۲۳۴۵۶")
    assert "اتصال تأیید شد" in telegram.last.text
    assert (await manager.page(0, 4))[1] == 0
    confirmation = telegram.button("✅ تأیید و ذخیره")
    await telegram.callback(confirmation)
    assert (await manager.page(0, 4))[1] == 1
    await telegram.callback(confirmation)
    panels, total, _ = await manager.page(0, 4)
    assert total == 1 and panels[0].status == "online"
    assert (await manager.panel(panels[0].id))[1] == (1200, 0, 0)
    assert sum(isinstance(method, DeleteMessage) for method in telegram.events) == 3
    for method in telegram.events:
        if isinstance(method, (SendMessage, EditMessageText)):
            assert "pw-example" not in method.text and "۱۲۳۴۵۶" not in method.text


@pytest.mark.asyncio
async def test_telegram_invalid_connection_edit_preserves_saved_data_and_delete_needs_confirmation(telegram, manager):
    panel_id = await seed(manager, draft())
    await telegram.text("/start")
    await telegram.press("🖥 مدیریت پنل‌ها")
    await telegram.press("📋 Germany")
    await telegram.press("✏️ ویرایش")
    await telegram.press("آدرس کامل پنل")
    await telegram.text("https://offline.example/")
    await telegram.press("بررسی و ادامه")
    assert "آفلاین" in telegram.last.text
    assert (await manager.panel(panel_id))[0].base_url == draft().connection.base_url
    await telegram.press("اصلاح اطلاعات")
    await telegram.press("آدرس کامل پنل")
    await telegram.text("https://new.example/path/")
    await telegram.press("بررسی و ادامه")
    assert (await manager.panel(panel_id))[0].base_url == draft().connection.base_url
    await telegram.press("✅ تأیید و ذخیره")
    assert (await manager.panel(panel_id))[0].base_url == "https://new.example/path/"
    await telegram.press("📋 جزئیات پنل")
    await telegram.press("🗑 حذف")
    assert "Germany" in telegram.last.text
    abandoned = telegram.button("🗑 تأیید حذف")
    await telegram.press("✖️ لغو")
    await telegram.callback(abandoned)
    assert (await manager.page(0, 4))[1] == 1
    await telegram.press("🗑 حذف")
    await telegram.press("🗑 تأیید حذف")
    assert (await manager.page(0, 4))[1] == 0


@pytest.mark.asyncio
async def test_telegram_pagination_and_refresh_preserve_other_panels_when_one_is_offline(telegram, manager, monkeypatch):
    address = "https://first.example/"
    panel_id = await seed(manager, draft(name="Panel 0", url=address))
    for number in range(1, 5):
        await seed(manager, draft(name=f"Panel {number}"))
    authenticate = MockAdapter.authenticate

    async def simulate_outage(self, **kwargs):
        if self.base_url == address:
            raise PanelUnavailable("پنل در دسترس نیست.")
        await authenticate(self, **kwargs)

    monkeypatch.setattr(MockAdapter, "authenticate", simulate_outage)
    await telegram.text("/start")
    await telegram.press("🖥 مدیریت پنل‌ها")
    assert "Panel 4" not in telegram.last.text
    await telegram.press("بعدی ▶️")
    assert "Panel 4" in telegram.last.text
    await telegram.press("🔄 به‌روزرسانی وضعیت همه")
    assert "🟢 آنلاین: 4" in telegram.last.text and "🔴 آفلاین: 1" in telegram.last.text
    stored, _ = await manager.panel(panel_id)
    assert stored.status == "offline"
    assert stored.last_checked_at > stored.last_online_at


@pytest.mark.asyncio
async def test_edit_revalidates_saved_sources_and_conflicting_updates_are_not_overwritten(manager):
    panel_id = await seed(manager, draft())
    async with manager.sessions.begin() as session:
        session.add_all([
            TrafficSource(panel_id=panel_id, source_type="outbound", source_identifier=tag, source_display_name=tag)
            for tag in ("retained", "removed")
        ])
    original = await manager.edit_snapshot(panel_id)
    modified = replace(original.data, connection=replace(original.data.connection, panel_version="3.4.2"))
    verified = await manager.check(modified.connection, sources=original.sources)
    await manager.save(modified, verified, original=original)
    fresh = await manager.edit_snapshot(panel_id)
    assert fresh.sources == frozenset({("outbound", "retained")})
    with pytest.raises(PanelChanged):
        await manager.save(replace(original.data, name="Stale"), None, original=original)
    with pytest.raises(PanelChanged):
        await manager.delete(original.panel)
    await manager.delete(fresh.panel)
    async with manager.sessions() as session:
        assert not (await session.scalars(select(Tariff))).all()
        assert not (await session.scalars(select(TrafficSource))).all()


@pytest.mark.asyncio
async def test_failed_add_can_be_corrected_and_cancelled_without_creating_a_panel(telegram, manager):
    await telegram.text("/start")
    await telegram.press("➕ افزودن پنل")
    await telegram.press("ثنایی نسخهٔ ۲")
    for value in ("https://panel.example/", "example-user", "invalid", "Panel"):
        await telegram.text(value)
    for _ in range(3):
        await telegram.press("رد کردن")
    assert "خطای احراز هویت" in telegram.last.text
    assert (await manager.page(0, 4))[1] == 0
    await telegram.press("اصلاح اطلاعات")
    await telegram.press("رمز پنل")
    await telegram.text("pw-example")
    await telegram.press("بررسی و ادامه")
    assert "اتصال تأیید شد" in telegram.last.text
    await telegram.text("/cancel")
    assert (await manager.page(0, 4))[1] == 0
    assert telegram.button("➕ افزودن پنل")


@pytest.mark.asyncio
async def test_manual_check_accepts_interactive_two_factor(telegram, manager):
    value = draft(url="https://two-factor.example/")
    panel_id = await manager.save(value, await manager.check(value.connection, code=SecretStr("123456")))
    await telegram.text("/start")
    await telegram.press("🖥 مدیریت پنل‌ها")
    await telegram.press("🔄 تست اتصال")
    assert "شش‌رقمی" in telegram.last.text
    await telegram.text("۱۲۳۴۵۶")
    assert "آنلاین" in telegram.last.text
    assert (await manager.panel(panel_id))[0].status == "online"
    assert any(isinstance(method, DeleteMessage) for method in telegram.events[-3:])


def sample(tag, upload, download):
    return OutboundTraffic(tag, upload, download, upload + download, datetime(2026, 12, 10, 12, tzinfo=UTC))


@pytest.mark.asyncio
@pytest.mark.parametrize(("version", "label"), [("2.9.4", "ثنایی نسخهٔ ۲"), ("3.4.2", "ثنایی نسخهٔ ۳")])
async def test_outbound_report_saves_defaults_and_refresh_keeps_a_partial_selection(
    telegram, manager, monkeypatch, version, label
):
    value = draft()
    panel_id = await seed(manager, replace(value, connection=replace(value.connection, panel_version=version)))
    button_label = f"Germany | {label}"
    other = draft(name="PasarGuard")
    await seed(manager, replace(other, connection=replace(other.connection, panel_type="pasarguard", panel_version="5.6.0")))
    readings = [sample("proxy", 750_000_000, 250_000_000), sample("direct", 2_000_000_000, 0), sample("idle", 0, 0)]

    async def get_outbound_traffic(self):
        return tuple(readings)

    monkeypatch.setattr(MockAdapter, "get_outbound_traffic", get_outbound_traffic, raising=False)
    await telegram.text("/start")
    await telegram.press("📊 حجم مصرفی")
    await telegram.press("دریافت مصرف یک پنل")
    assert telegram.button(button_label)
    assert telegram.button("PasarGuard | پاسارگارد")
    await telegram.press(button_label)
    assert telegram.button("☑️ proxy") and telegram.button("☑️ idle")
    await telegram.press("☑️ direct")
    await telegram.press("💾 ذخیره پیش‌فرض")
    async with manager.sessions() as session:
        sources = await session.scalars(select(TrafficSource).where(TrafficSource.panel_id == panel_id))
        assert {item.source_identifier for item in sources} == {"proxy", "idle"}
    await telegram.press("📊 مشاهده گزارش")
    assert "مجموع مصرف انتخاب‌شده: 0.93 GB" in telegram.last.text
    assert "آپلود: 0.70 GB\nدانلود: 0.23 GB" in telegram.last.text
    assert "direct" not in telegram.last.text
    await telegram.press("✖️ لغو")
    await telegram.press("📊 حجم مصرفی")
    await telegram.press("دریافت مصرف یک پنل")
    await telegram.press(button_label)
    assert telegram.button("☑️ proxy") and telegram.button("☑️ idle")
    await telegram.press("📊 مشاهده گزارش")

    readings[:] = [sample("direct", 2_000_000_000, 0), sample("idle", 0, 0)]
    await telegram.press("🔄 به‌روزرسانی گزارش")
    assert "گزارش ناقص" in telegram.last.text
    assert "مجموع مصرف خروجی‌های دارای آمار: 0.00 GB" in telegram.last.text
    assert "proxy\nآمار در دسترس نیست" in telegram.last.text
    readings[:] = [sample("direct", 2_000_000_000, 0)]
    await telegram.press("🔄 به‌روزرسانی گزارش")
    assert "مجموع مصرف در دسترس نیست" in telegram.last.text
    assert "0.00" not in telegram.last.text


@pytest.mark.asyncio
async def test_outbound_selector_paginates_long_tags_and_uses_opaque_callback_data(telegram, manager, monkeypatch):
    panel_id = await seed(manager, draft())
    tags = [f"outbound-{i}-" + ("ت" * 150 if i == 7 else "tag") for i in range(8)]

    async def get_outbound_traffic(self):
        return tuple(sample(tag, 1_000_000_000, 0) for tag in tags)

    monkeypatch.setattr(MockAdapter, "get_outbound_traffic", get_outbound_traffic, raising=False)
    await telegram.text("/start")
    await telegram.press("🖥 مدیریت پنل‌ها")
    await telegram.press("📊 مصرف")
    await telegram.press("لغو انتخاب همه")
    await telegram.press("⬜ outbound-0-tag")
    await telegram.press("بعدی ▶️")
    button = next(
        button for row in telegram.last.reply_markup.inline_keyboard for button in row if "outbound-7-" in button.text
    )
    assert len(button.callback_data.encode()) <= 64
    assert "outbound-" not in button.callback_data
    await telegram.callback(button.callback_data)
    await telegram.press("📊 مشاهده گزارش")
    assert "مجموع مصرف انتخاب‌شده: 1.86 GB" in telegram.last.text
    assert "↩️ جزئیات پنل" in [button.text for row in telegram.last.reply_markup.inline_keyboard for button in row]
    await telegram.press("↩️ جزئیات پنل")
    assert str(panel_id) in telegram.button("📊 مصرف")


@pytest.mark.asyncio
async def test_missing_traffic_and_interactive_2fa_do_not_fabricate_results(telegram, manager, monkeypatch):
    value = draft(url="https://two-factor.example/")
    await manager.save(value, await manager.check(value.connection, code=SecretStr("123456")))
    original_auth = MockAdapter.authenticate
    reading = []

    async def authenticate(self, *, two_factor_code=None):
        await original_auth(self, two_factor_code=two_factor_code)
        self.authenticated = True

    async def get_outbound_traffic(self):
        if not getattr(self, "authenticated", False):
            await self.authenticate()
        return tuple(reading)

    monkeypatch.setattr(MockAdapter, "authenticate", authenticate)
    monkeypatch.setattr(MockAdapter, "get_outbound_traffic", get_outbound_traffic, raising=False)
    await telegram.text("/start")
    await telegram.press("🖥 مدیریت پنل‌ها")
    await telegram.press("📊 مصرف")
    assert "شش‌رقمی" in telegram.last.text
    await telegram.text("۱۲۳۴۵۶")
    assert "موجود نیست" in telegram.last.text and "0.00" not in telegram.last.text
    reading.append(sample("proxy", 123, 123))
    await telegram.press("🔄 تلاش دوباره")
    await telegram.text("۱۲۳۴۵۶")
    assert telegram.button("☑️ proxy")
    assert sum(isinstance(method, DeleteMessage) for method in telegram.events) == 2


@pytest.mark.asyncio
async def test_saving_defaults_rejects_stale_panel_revision_and_keeps_other_source_types(manager, monkeypatch):
    panel_id = await seed(manager, draft())
    async with manager.sessions.begin() as session:
        session.add_all([
            TrafficSource(panel_id=panel_id, source_type="admin", source_identifier="8", source_display_name="user"),
            TrafficSource(panel_id=panel_id, source_type="outbound", source_identifier="stale", source_display_name="old"),
        ])

    async def get_outbound_traffic(self):
        return (sample("active", 1, 0),)

    monkeypatch.setattr(MockAdapter, "get_outbound_traffic", get_outbound_traffic, raising=False)
    panel, _ = await manager.panel(panel_id)
    service = TrafficService(manager)
    original = await service.read_outbounds(panel)
    assert original.defaults == frozenset({"stale"})
    with pytest.raises(TrafficUnavailable):
        await service.save_outbound_defaults(original, frozenset({"stale"}))
    refreshed = await service.save_outbound_defaults(original, frozenset({"active"}))
    assert refreshed.defaults == frozenset({"active"})
    with pytest.raises(PanelChanged):
        await service.save_outbound_defaults(original, frozenset())
    result = await manager.edit_snapshot(panel_id)
    assert result.sources == frozenset({("admin", "8"), ("outbound", "active")})


def pasar_draft(name="Pasar"):
    value = draft(name=name)
    return replace(value, connection=replace(value.connection, panel_type="pasarguard", panel_version="5.6.0"))


class MockAdminReports:
    def __init__(self, monkeypatch, *, scope=AdminScope.ALL):
        self.scope = scope
        self.rows = {}
        self.requests = []

        async def admin_directory(_adapter):
            return AdminDirectory(tuple(sample.admin for sample in self.rows.values()), self.scope)

        async def usage(_adapter, ids):
            self.requests.append(ids)
            return AdminTrafficReport(
                tuple(self.rows[admin_id] for admin_id in ids if admin_id in self.rows),
                tuple(admin_id for admin_id in ids if admin_id not in self.rows),
                self.scope,
            )

        monkeypatch.setattr(MockAdapter, "get_admins", admin_directory, raising=False)
        monkeypatch.setattr(MockAdapter, "get_admin_traffic", usage, raising=False)

    def set(self, admin_id, name, used, lifetime=None):
        self.rows[admin_id] = AdminTraffic(
            PanelAdmin(admin_id, name), used, lifetime, datetime(2026, 12, 10, 12, tzinfo=UTC),
        )


@pytest.mark.asyncio
async def test_admin_select_all_across_pages_uses_ids_and_stores_defaults(telegram, manager, monkeypatch):
    panel_id = await seed(manager, pasar_draft())
    upstream = MockAdminReports(monkeypatch)
    for index in range(1, 9):
        upstream.set(index, f"admin-{index}", 1_000_000_000, 900_000_000_000)
    await telegram.text("/start")
    await telegram.press("📊 حجم مصرفی")
    await telegram.press("دریافت مصرف یک پنل")
    await telegram.press("Pasar | پاسارگارد")
    assert telegram.button("⬜ admin-1")
    await telegram.press("بعدی ▶️")
    await telegram.press("انتخاب همه")
    assert "تعداد انتخاب‌شده: 8" in telegram.last.text
    await telegram.press("لغو انتخاب همه")
    assert "تعداد انتخاب‌شده: 0" in telegram.last.text
    await telegram.press("انتخاب همه")
    await telegram.press("💾 ذخیره پیش‌فرض")
    async with manager.sessions() as session:
        sources = list(await session.scalars(select(TrafficSource).where(TrafficSource.panel_id == panel_id)))
        assert {(item.source_type, item.source_identifier, item.source_display_name) for item in sources} == {
            ("admin", str(index), f"admin-{index}") for index in range(1, 9)
        }
    await telegram.press("✅ تأیید انتخاب")
    assert upstream.requests == [tuple(range(1, 9))]
    assert "مجموع مصرف انتخاب‌شده: 7.45 GB" in telegram.last.text
    assert "900.00 GB" not in telegram.last.text
    assert "▸ admin-1" in telegram.last.text and "admin-8" not in telegram.last.text
    assert "صفحهٔ 1 از 2" in telegram.last.text
    await telegram.press("بعدی ▶️")
    assert "▸ admin-8" in telegram.last.text
    assert "مجموع مصرف انتخاب‌شده: 7.45 GB" in telegram.last.text


@pytest.mark.asyncio
async def test_admin_refresh_keeps_ids_and_reports_removed_or_missing_metrics(telegram, manager, monkeypatch):
    await seed(manager, pasar_draft())
    upstream = MockAdminReports(monkeypatch)
    upstream.set(1, "former-name", 1_000_000_000)
    upstream.set(2, "gone", 2_000_000_000)
    upstream.set(3, "missing-counter", None)
    await telegram.text("/start")
    await telegram.press("🖥 مدیریت پنل‌ها")
    await telegram.press("📊 مصرف")
    await telegram.press("انتخاب همه")
    await telegram.press("✅ تأیید انتخاب")
    assert "مجموع مصرف ادمین‌های دارای آمار: 2.79 GB" in telegram.last.text
    assert "مصرف جاری: در دسترس نیست" in telegram.last.text
    upstream.set(1, "new-name", 0)
    del upstream.rows[2]
    upstream.scope = AdminScope.VISIBLE
    await telegram.press("🔄 به‌روزرسانی گزارش")
    assert upstream.requests == [(1, 2, 3), (1, 2, 3)]
    assert "دامنهٔ دسترسی محدود است" in telegram.last.text
    assert "گزارش ناقص" in telegram.last.text
    assert "▸ new-name" in telegram.last.text and "former-name" not in telegram.last.text
    assert "شناسهٔ 2" in telegram.last.text
    assert "مجموع مصرف ادمین‌های دارای آمار: 0.00 GB" in telegram.last.text
    upstream.set(1, "new-name", None)
    await telegram.press("🔄 به‌روزرسانی گزارش")
    assert "مجموع مصرف در دسترس نیست" in telegram.last.text
    assert "0.00" not in telegram.last.text


@pytest.mark.asyncio
async def test_admin_defaults_revalidation_and_direct_report_for_current_account(telegram, manager, monkeypatch):
    panel_id = await seed(manager, pasar_draft())
    async with manager.sessions.begin() as session:
        session.add_all([
            TrafficSource(panel_id=panel_id, source_type="admin", source_identifier="1", source_display_name="old name"),
            TrafficSource(panel_id=panel_id, source_type="admin", source_identifier="2", source_display_name="removed"),
        ])
    upstream = MockAdminReports(monkeypatch, scope=AdminScope.CURRENT_ONLY)
    upstream.set(1, "current-admin", 4_000_000_000)
    await telegram.text("/start")
    await telegram.press("📊 حجم مصرفی")
    await telegram.press("دریافت مصرف یک پنل")
    await telegram.press("Pasar | پاسارگارد")
    assert "فقط حساب جاری" in telegram.last.text
    assert "1 ادمین پیش‌فرض دیگر قابل مشاهده نیست" in telegram.last.text
    assert telegram.button("☑️ current-admin")
    await telegram.press("📊 گزارش همین ادمین")
    assert upstream.requests == [(1,)]
    assert "3.73 GB" in telegram.last.text
    await telegram.press("↩️ بازگشت به انتخاب")
    await telegram.press("💾 ذخیره پیش‌فرض")
    assert "پیش‌فرض این پنل به‌روز شد" in telegram.last.text
    snapshot = await manager.edit_snapshot(panel_id)
    assert snapshot.sources == frozenset({("admin", "1")})


@pytest.mark.asyncio
async def test_admin_defaults_cannot_save_a_removed_id_or_overwrite_a_newer_selection(manager, monkeypatch):
    panel_id = await seed(manager, pasar_draft())
    upstream = MockAdminReports(monkeypatch)
    upstream.set(1, "first", 0)
    upstream.set(2, "second", 0)
    service = TrafficService(manager)
    panel, _ = await manager.panel(panel_id)
    original = await service.read_admins(panel)
    await service.save_admin_defaults(original, frozenset({1}))
    with pytest.raises(PanelChanged):
        await service.save_admin_defaults(original, frozenset({2}))
    panel, _ = await manager.panel(panel_id)
    current = await service.read_admins(panel)
    del upstream.rows[2]
    with pytest.raises(TrafficUnavailable):
        await service.save_admin_defaults(current, frozenset({2}))
    assert (await manager.edit_snapshot(panel_id)).sources == frozenset({("admin", "1")})


@pytest.mark.asyncio
async def test_admin_can_select_only_some_of_the_visible_accounts(telegram, manager, monkeypatch):
    await seed(manager, pasar_draft())
    upstream = MockAdminReports(monkeypatch, scope=AdminScope.VISIBLE)
    for index in range(1, 4):
        upstream.set(index, f"account-{index}", index * 1_000_000_000)
    await telegram.text("/start")
    await telegram.press("📊 حجم مصرفی")
    await telegram.press("دریافت مصرف یک پنل")
    await telegram.press("Pasar | پاسارگارد")
    await telegram.press("⬜ account-1")
    await telegram.press("⬜ account-3")
    await telegram.press("✅ تأیید انتخاب")
    assert upstream.requests == [(1, 3)]
    assert "مجموع مصرف انتخاب‌شده: 3.73 GB" in telegram.last.text
    assert "account-2" not in telegram.last.text


async def add_default(manager, panel_id, source_type, identifier):
    async with manager.sessions.begin() as session:
        session.add(TrafficSource(
            panel_id=panel_id, source_type=source_type, source_identifier=identifier,
            source_display_name=identifier,
        ))


@pytest.mark.asyncio
async def test_mixed_report_keeps_independent_choices_and_retries_only_the_failed_panel(telegram, manager, monkeypatch):
    await seed(manager, draft(name="Sanaei"))
    pasar_id = await seed(manager, pasar_draft())
    await add_default(manager, pasar_id, "admin", "2")
    upstream = MockAdminReports(monkeypatch)
    upstream.set(1, "unselected-admin", 40_000_000_000)
    upstream.set(2, "chosen-admin", 2_000_000_000, 900_000_000_000)
    calls = {"sanaei": 0, "pasar": 0}
    original_usage = MockAdapter.get_admin_traffic

    async def get_outbound_traffic(_adapter):
        calls["sanaei"] += 1
        return (sample("proxy", 750_000_000, 250_000_000), sample("direct", 120_000_000_000, 0))

    async def get_admin_usage(adapter, ids):
        calls["pasar"] += 1
        if calls["pasar"] == 1:
            raise PanelUnavailable("پنل موقتاً در دسترس نیست.")
        return await original_usage(adapter, ids)

    monkeypatch.setattr(MockAdapter, "get_outbound_traffic", get_outbound_traffic, raising=False)
    monkeypatch.setattr(MockAdapter, "get_admin_traffic", get_admin_usage)
    await telegram.text("/start")
    await telegram.press("📊 حجم مصرفی")
    await telegram.press("دریافت مصرف چند پنل")
    await telegram.press("⬜ Sanaei | ثنایی نسخهٔ ۲")
    await telegram.press("⬜ Pasar | پاسارگارد")
    await telegram.press("✅ تأیید و ادامه")
    await telegram.press("انتخاب خروجی‌ها")
    await telegram.press("⬜ proxy")
    await telegram.press("✅ تأیید منابع این پنل")
    await telegram.press("استفاده از پیش‌فرض این پنل")
    await telegram.press("✅ دریافت گزارش")

    assert "گزارش ناقص" in telegram.last.text
    assert "مجموع مصرف پنل‌های دارای اطلاعات معتبر: 0.93 GB" in telegram.last.text
    assert "ناموفق 1" in telegram.last.text
    assert calls == {"sanaei": 2, "pasar": 1}

    await telegram.press("تلاش دوباره برای موارد ناموفق یا ناقص")
    assert calls == {"sanaei": 2, "pasar": 2}
    assert upstream.requests == [(2,)]
    assert "مجموع مصرف: 2.79 GB" in telegram.last.text
    assert "کامل 2" in telegram.last.text
    await telegram.press("📋 Pasar")
    assert "▸ chosen-admin" in telegram.last.text
    assert "unselected-admin" not in telegram.last.text and "900.00 GB" not in telegram.last.text
    await telegram.press("↩️ گزارش مجموع")
    await telegram.press("🔄 به‌روزرسانی گزارش")
    assert calls == {"sanaei": 3, "pasar": 3}
    assert upstream.requests == [(2,), (2,)]
    assert "مجموع مصرف: 2.79 GB" in telegram.last.text


@pytest.mark.asyncio
async def test_all_panels_report_uses_fresh_code_only_for_the_challenged_panel(telegram, manager, monkeypatch):
    value = draft(name="Protected", url="https://two-factor.example/")
    panel_id = await manager.save(value, await manager.check(value.connection, code=SecretStr("123456")))
    other_id = await seed(manager, draft(name="Ordinary"))
    for item in (panel_id, other_id):
        await add_default(manager, item, "outbound", "proxy")
    original_auth = MockAdapter.authenticate
    reads = []

    async def authenticate(self, *, two_factor_code=None):
        await original_auth(self, two_factor_code=two_factor_code)
        self.authenticated = True

    async def get_outbound_traffic(self):
        if not getattr(self, "authenticated", False):
            await self.authenticate()
        reads.append(self.base_url)
        return (sample("proxy", 1_000_000_000, 0),)

    monkeypatch.setattr(MockAdapter, "authenticate", authenticate)
    monkeypatch.setattr(MockAdapter, "get_outbound_traffic", get_outbound_traffic, raising=False)
    await telegram.text("/start")
    await telegram.press("📊 حجم مصرفی")
    await telegram.press("دریافت مصرف تمام پنل‌ها")
    assert "تعداد انتخاب‌شده: 2" in telegram.last.text
    await telegram.press("✅ تأیید و ادامه")
    await telegram.press("استفاده از پیش‌فرض همهٔ پنل‌ها")
    await telegram.press("✅ دریافت گزارش")
    assert reads == ["https://panel.example/custom/"]
    assert "گزارش ناقص" in telegram.last.text
    await telegram.press("🔐 ورود کد")
    await telegram.text("۱۲۳۴۵۶")
    assert reads == ["https://panel.example/custom/", "https://two-factor.example/"]
    assert "مجموع مصرف: 1.86 GB" in telegram.last.text
    assert sum(isinstance(method, DeleteMessage) for method in telegram.events) == 1


@pytest.mark.asyncio
async def test_batch_is_bounded_and_deduplicates_panels_without_fabricating_results(manager, monkeypatch):
    manager.check_slots = asyncio.Semaphore(2)
    panels = [
        (await manager.panel(await seed(manager, draft(name=f"Panel {index}", url=f"https://p{index}.example/"))))[0]
        for index in range(5)
    ]
    await add_default(manager, panels[0].id, "outbound", "proxy")
    active = peak = 0
    called = []

    async def get_outbound_traffic(self):
        nonlocal active, peak
        called.append(self.base_url)
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0.01)
            return (sample("proxy", 2**53 + 1, 0), sample("idle", 0, 0))
        finally:
            active -= 1

    monkeypatch.setattr(MockAdapter, "get_outbound_traffic", get_outbound_traffic, raising=False)
    service = MultiPanelTrafficService(TrafficService(manager))
    selections = [
        TrafficSelection(panels[0]),
        TrafficSelection(panels[1], frozenset({"proxy", "gone"})),
        TrafficSelection(panels[2], frozenset({"idle"})),
        TrafficSelection(panels[3], frozenset({"gone"})),
        TrafficSelection(panels[4]),
        TrafficSelection(panels[0], frozenset({"idle"})),
    ]
    report = await service.collect(selections)
    assert peak == 2
    assert len(called) == 5 and len(set(called)) == 5
    assert len(report.results) == 5
    assert report.total_bytes == 3 * (2**53 + 1)
    assert [item.total_bytes for item in report.results] == [2**53 + 1, 2**53 + 1, 0, None, 2**53 + 1]
    assert [item.complete for item in report.results] == [True, False, True, False, True]
    assert [item.panel.id for item in report.retryable] == [panels[index].id for index in (1, 3)]


@pytest.mark.asyncio
async def test_batch_handles_deleted_panel_without_erasing_other_results(manager, monkeypatch):
    first = (await manager.panel(await seed(manager, draft(name="One"))))[0]
    deleted = (await manager.panel(await seed(manager, draft(name="Two"))))[0]
    await manager.delete(deleted)

    async def get_outbound_traffic(self):
        return (sample("proxy", 1, 0),)

    monkeypatch.setattr(MockAdapter, "get_outbound_traffic", get_outbound_traffic, raising=False)
    service = MultiPanelTrafficService(TrafficService(manager))
    report = await service.collect([TrafficSelection(panel, frozenset({"proxy"})) for panel in (first, deleted)])
    assert report.total_bytes == 1
    assert report.results[0].complete and report.results[1].total_bytes is None
    assert "تغییر کرده" in report.results[1].error


@pytest.mark.asyncio
async def test_custom_admin_choices_are_independent_and_survive_return_to_panel_selection(telegram, manager, monkeypatch):
    await seed(manager, pasar_draft("First"))
    await seed(manager, pasar_draft("Second"))
    upstream = MockAdminReports(monkeypatch)
    upstream.set(1, "alpha", 1_000_000_000)
    upstream.set(2, "beta", 3_000_000_000)
    await telegram.text("/start")
    await telegram.press("📊 حجم مصرفی")
    await telegram.press("دریافت مصرف چند پنل")
    await telegram.press("انتخاب همه")
    await telegram.press("✅ تأیید و ادامه")
    await telegram.press("انتخاب ادمین‌ها")
    await telegram.press("⬜ alpha")
    await telegram.press("✅ تأیید منابع این پنل")
    await telegram.press("انتخاب ادمین‌ها")
    await telegram.press("⬜ beta")
    await telegram.press("✅ تأیید منابع این پنل")
    await telegram.press("✅ دریافت گزارش")
    assert set(upstream.requests) == {(1,), (2,)}
    assert "مجموع مصرف: 3.73 GB" in telegram.last.text
    await telegram.press("↩️ بازگشت به انتخاب پنل‌ها")
    await telegram.press("✅ تأیید و ادامه")
    await telegram.press("ادامه با انتخاب فعلی")
    await telegram.press("ادامه با انتخاب فعلی")
    await telegram.press("✅ دریافت گزارش")
    assert upstream.requests.count((1,)) == upstream.requests.count((2,)) == 2
    assert "مجموع مصرف: 3.73 GB" in telegram.last.text


@pytest.mark.asyncio
async def test_tariff_menu_edits_name_and_price_and_cost_returns_to_outbound_report(telegram, manager, monkeypatch):
    panel_id = await seed(manager, draft())

    async def get_outbound_traffic(_adapter):
        return (sample("proxy", 750_000_000, 500_000_000),)

    monkeypatch.setattr(MockAdapter, "get_outbound_traffic", get_outbound_traffic, raising=False)
    await telegram.text("/start")
    await telegram.press("🖥 مدیریت پنل‌ها")
    await telegram.press("🏷 تعرفه‌ها")
    await telegram.press("نام تعرفه 1")
    await telegram.text("شبانه")
    await telegram.press("قیمت تعرفه 2")
    await telegram.text("-100")
    assert "غیرمنفی" in telegram.last.text
    await telegram.text("۲۰۰۰")
    profile = await PricingService(manager).profile(panel_id)
    assert [(rate.name, rate.price) for rate in profile.tariffs] == [
        ("شبانه", 1200), ("تعرفه دوم", 2000), ("تعرفه سوم", None),
    ]
    await telegram.press("↩️ جزئیات پنل")
    await telegram.press("💰 هزینه")
    await telegram.press("📊 مشاهده گزارش")
    assert telegram.button("شبانه | 1,200 تومان / GB")
    assert telegram.button("تعرفه دوم | 2,000 تومان / GB")
    assert len(telegram.last.reply_markup.inline_keyboard) == 4
    await telegram.press("همهٔ تعرفه‌های فعال")
    assert "مجموع هزینه شبانه: 1,397 تومان" in telegram.last.text
    assert "مجموع هزینه تعرفه دوم: 2,328 تومان" in telegram.last.text
    assert "تعرفه سوم" not in telegram.last.text
    await telegram.press("↩️ بازگشت به گزارش مصرف")
    assert "مجموع مصرف انتخاب‌شده: 1.16 GB" in telegram.last.text
    await telegram.press("💰 محاسبه هزینه")
    await telegram.press("شبانه | 1,200 تومان / GB")
    assert "مجموع هزینه شبانه: 1,397 تومان" in telegram.last.text


@pytest.mark.asyncio
async def test_admin_cost_from_main_menu_matches_dashboard_gigabytes(telegram, manager, monkeypatch):
    await seed(manager, pasar_draft())
    upstream = MockAdminReports(monkeypatch)
    upstream.set(1, "account", 1024**3, 70 * 1024**3)
    await telegram.text("/start")
    await telegram.press("💰 محاسبه هزینه مصرف")
    await telegram.press("محاسبه هزینهٔ یک پنل")
    await telegram.press("Pasar | پاسارگارد")
    await telegram.press("📊 گزارش همین ادمین")
    await telegram.press("تعرفه اول | 1,200 تومان / GB")
    assert "مصرف: 1.00 GB" in telegram.last.text
    assert "مجموع هزینه تعرفه اول: 1,200 تومان" in telegram.last.text
    assert "70.00" not in telegram.last.text


@pytest.mark.asyncio
async def test_multi_panel_cost_uses_own_prices_and_marks_missing_traffic_and_rates(telegram, manager, monkeypatch):
    first = await seed(manager, replace(draft("First", "https://first.example/"), tariffs=(2000, 0, 0)))
    second = await seed(manager, replace(pasar_draft("Second"), tariffs=(1500, 0, 0)))
    third = await seed(manager, replace(draft("Third", "https://third.example/"), tariffs=(0, 0, 0)))
    failed = await seed(manager, draft("Failed", "https://failed.example/"))
    for panel_id in (first, third, failed):
        await add_default(manager, panel_id, "outbound", "proxy")
    await add_default(manager, second, "admin", "2")
    upstream = MockAdminReports(monkeypatch)
    upstream.set(2, "admin", 200 * 10**9)

    async def get_outbound_traffic(self):
        if self.base_url == "https://failed.example/":
            raise PanelUnavailable("پنل موقتاً در دسترس نیست.")
        value = 100 if self.base_url == "https://first.example/" else 25
        return (sample("proxy", value * 10**9, 0),)

    monkeypatch.setattr(MockAdapter, "get_outbound_traffic", get_outbound_traffic, raising=False)
    await telegram.text("/start")
    await telegram.press("📊 حجم مصرفی")
    await telegram.press("دریافت مصرف تمام پنل‌ها")
    await telegram.press("✅ تأیید و ادامه")
    await telegram.press("استفاده از پیش‌فرض همهٔ پنل‌ها")
    await telegram.press("✅ دریافت گزارش")
    await telegram.press("💰 محاسبه هزینه")
    await telegram.press("تعرفه اول")
    assert "مجموع ناقص تعرفه اول: 465,661 تومان" in telegram.last.text
    assert "هزینه: 186,265 تومان" in telegram.last.text
    assert "هزینه: 279,397 تومان" in telegram.last.text
    assert "این تعرفه برای پنل فعال نیست" in telegram.last.text
    assert "پنل موقتاً در دسترس نیست" in telegram.last.text
    await telegram.press("↩️ بازگشت به گزارش مصرف")
    assert "مجموع مصرف پنل‌های دارای اطلاعات معتبر: 302.68 GB" in telegram.last.text


@pytest.mark.asyncio
async def test_tariff_edits_are_atomic_and_quotes_use_current_rates_for_the_same_endpoint(manager):
    panel_id = await seed(manager, draft())
    pricing = PricingService(manager)
    initial = await pricing.profile(panel_id)
    renamed = await pricing.edit(initial.panel, 1, name="رقابتی")
    with pytest.raises(PanelChanged):
        await pricing.edit(initial.panel, 1, price=800)
    updated = await pricing.edit(renamed.panel, 1, price=0)
    assert (updated.tariffs[0].name, updated.tariffs[0].price) == ("رقابتی", None)
    (current,) = await pricing.rates_for((PanelConsumption(initial.panel, 10**9, True),))
    assert (current.rates[0].name, current.rates[0].price) == ("رقابتی", None)
    original = await manager.edit_snapshot(panel_id)
    changed = replace(original.data, connection=replace(original.data.connection, base_url="https://different.example/"))
    await manager.save(changed, await manager.check(changed.connection), original=original)
    (stale,) = await pricing.rates_for((PanelConsumption(initial.panel, 10**9, True),))
    assert not stale.rates and stale.rates_unavailable


@pytest.mark.asyncio
async def test_cost_menu_with_no_active_tariff_returns_to_the_same_usage_report(telegram, manager, monkeypatch):
    await seed(manager, replace(draft(), tariffs=(0, 0, 0)))

    async def get_outbound_traffic(_adapter):
        return (sample("proxy", 1_000_000_000, 0),)

    monkeypatch.setattr(MockAdapter, "get_outbound_traffic", get_outbound_traffic, raising=False)
    await telegram.text("/start")
    await telegram.press("🖥 مدیریت پنل‌ها")
    await telegram.press("📊 مصرف")
    await telegram.press("📊 مشاهده گزارش")
    await telegram.press("💰 محاسبه هزینه")
    assert "تعرفهٔ فعالی ثبت نشده است" in telegram.last.text
    assert len(telegram.last.reply_markup.inline_keyboard) == 1
    await telegram.press("↩️ بازگشت به گزارش مصرف")
    assert "مجموع مصرف انتخاب‌شده: 0.93 GB" in telegram.last.text


@pytest.mark.asyncio
async def test_default_outbound_report_includes_direct_block_and_new_counters(telegram, manager, monkeypatch):
    await seed(manager, draft())
    readings = [sample("direct", 10**9, 0), sample("block", 10**9, 0), sample("proxy", 0, 10**9)]

    async def get_outbound_traffic(self):
        return tuple(readings)

    monkeypatch.setattr(MockAdapter, "get_outbound_traffic", get_outbound_traffic, raising=False)
    await telegram.text("/start")
    await telegram.press("🖥 مدیریت پنل‌ها")
    await telegram.press("📊 مصرف")
    for tag in ("direct", "block", "proxy"):
        assert telegram.button(f"☑️ {tag}")
    await telegram.press("📊 مشاهده گزارش")
    assert "مجموع مصرف انتخاب‌شده: 2.79 GB" in telegram.last.text
    readings.append(sample("new", 10**9, 0))
    await telegram.press("🔄 به‌روزرسانی گزارش")
    assert "مجموع مصرف انتخاب‌شده: 3.73 GB" in telegram.last.text


@pytest.mark.asyncio
async def test_monitor_settings_are_persisted_through_telegram(telegram, manager):
    from app.config import Settings
    from app.services.monitoring_settings import MonitoringSettings

    await telegram.text("/start")
    await telegram.press("⚙️ تنظیمات")
    assert "فاصلهٔ بررسی: 60 ثانیه" in telegram.last.text
    await telegram.press("فعال‌کردن هشدارها")
    assert "هشدار تغییر وضعیت: فعال" in telegram.last.text
    await telegram.press("تغییر فاصلهٔ بررسی")
    await telegram.text("۰")
    assert "صحیح مثبت" in telegram.last.text
    await telegram.text("۹۰")
    await telegram.press("تغییر تعداد خطاهای متوالی")
    await telegram.text("۲")
    options = await MonitoringSettings(manager.sessions, Settings(_env_file=None)).get()
    assert (options.interval, options.failure_threshold, options.notifications_enabled) == (90, 2, True)


@pytest.mark.asyncio
async def test_monitor_retries_and_notifies_only_at_confirmed_transitions(manager, monkeypatch):
    from app.config import Settings
    from app.services.monitoring import MonitorService
    from app.services.monitoring_settings import MonitoringSettings

    panel_id = await seed(manager, draft())
    settings = MonitoringSettings(manager.sessions, Settings(_env_file=None))
    await settings.update(failure_threshold=2, notifications_enabled=True)
    alert = AsyncMock()
    service = MonitorService(manager, settings, alert)
    responses = []
    calls = []

    async def authenticate(self, *, two_factor_code=None):
        calls.append(self.base_url)
        if responses:
            response = responses.pop(0)
            if response is not None:
                raise response

    monkeypatch.setattr(MockAdapter, "authenticate", authenticate)
    monkeypatch.setattr("app.services.monitoring._RETRY_DELAYS", (0, 0))
    for cycle in range(3):
        responses.extend(PanelUnavailable("قطع ارتباط") for _ in range(3))
        await service.check_once()
        assert alert.await_count == (0 if cycle == 0 else 1)

    panel, _ = await manager.panel(panel_id)
    assert panel.status == "offline"
    assert panel.last_checked_at > panel.last_online_at
    assert len(calls) == 9
    outage = alert.await_args.args[0]
    assert not outage.recovered

    restarted = MonitorService(manager, settings, alert)
    responses.extend(PanelUnavailable("قطع ارتباط") for _ in range(3))
    await restarted.check_once()
    assert alert.await_count == 1
    await restarted.check_once()
    recovery = alert.await_args.args[0]
    assert recovery.recovered and recovery.outage_since == outage.outage_since
    assert recovery.checked_at >= outage.checked_at
    await restarted.check_once()
    assert alert.await_count == 2
    panel, _ = await manager.panel(panel_id)
    assert panel.status == "online" and panel.last_online_at == panel.last_checked_at


@pytest.mark.asyncio
async def test_monitor_does_not_overlap_or_retry_an_authentication_failure(manager, monkeypatch):
    from app.config import Settings
    from app.services.monitoring import MonitorService
    from app.services.monitoring_settings import MonitoringSettings

    panel_id = await seed(manager, draft())
    settings = MonitoringSettings(manager.sessions, Settings(_env_file=None))
    await settings.update(failure_threshold=1, notifications_enabled=True)
    alert = AsyncMock()
    service = MonitorService(manager, settings, alert)
    began = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def authenticate(self, *, two_factor_code=None):
        calls.append(self.base_url)
        began.set()
        await release.wait()
        raise TwoFactorRequired("کد ورود لازم است.")

    monkeypatch.setattr(MockAdapter, "authenticate", authenticate)
    first = asyncio.create_task(service.check_once())
    try:
        await asyncio.wait_for(began.wait(), timeout=1)
        await asyncio.wait_for(service.check_once(), timeout=1)
    finally:
        release.set()
        await first
    assert len(calls) == 1
    alert.assert_not_awaited()
    assert (await manager.panel(panel_id))[0].status == "authentication_failed"


@pytest.mark.asyncio
async def test_alert_targets_only_authorized_telegram_ids_and_isolates_failed_delivery(manager):
    from zoneinfo import ZoneInfo
    from aiogram.exceptions import TelegramBadRequest
    from app.handlers.monitor_alerts import send_monitor_alert
    from app.services.monitoring import MonitorTransition

    panel, _ = await manager.panel(await seed(manager, draft()))
    now = datetime.now(UTC)
    bot = Bot(BOT_TOKEN)
    sent = []

    async def send(user_id, text, **_kwargs):
        sent.append((user_id, text))
        if user_id == 7:
            raise TelegramBadRequest(method=SendMessage(chat_id=user_id, text=text), message="test")

    bot.send_message = send
    async with bot:
        await send_monitor_alert(bot, frozenset({7, 42}), ZoneInfo("UTC"), MonitorTransition(panel, now, now, False))
    assert {user_id for user_id, _ in sent} == {7, 42}
    assert all("هشدار قطع ارتباط" in text for _, text in sent)


@pytest.mark.asyncio
async def test_monitor_reuses_adapter_until_connection_changes_and_then_closes_it(manager):
    from app.config import Settings
    from app.services.monitoring import MonitorService
    from app.services.monitoring_settings import MonitoringSettings

    panel_id = await seed(manager, draft())
    created = []
    closed = []

    class StatefulAdapter(MockAdapter):
        def __init__(self, base_url, password):
            super().__init__(base_url, password)
            created.append(self)

        async def close(self):
            closed.append(self)

    manager.adapter_factory = lambda _type, _version, url, _username, password, **kwargs: StatefulAdapter(url, password)
    options = MonitoringSettings(manager.sessions, Settings(_env_file=None))
    monitor = MonitorService(manager, options, AsyncMock())
    await monitor.check_once()
    await monitor.check_once()
    assert len(created) == 1 and not closed
    old = await manager.edit_snapshot(panel_id)
    changed = replace(old.data, connection=replace(old.data.connection, base_url="https://replacement.example/"))
    await manager.save(changed, await manager.check(changed.connection), original=old)
    assert len(created) == 2 and closed == [created[1]]
    await monitor.check_once()
    assert len(created) == 3 and closed == [created[1], created[0]]
    await monitor.close()
    assert closed == [created[1], created[0], created[2]]


@pytest.mark.asyncio
async def test_group_settings_creates_forum_topics_and_audits_settings(telegram, manager, monkeypatch):
    from types import SimpleNamespace
    from app.services.group_reports import TOPICS

    group_id = -1001234567890
    bot = telegram.bot
    monkeypatch.setattr(bot, "get_chat", AsyncMock(return_value=SimpleNamespace(type="supergroup", is_forum=True)))
    monkeypatch.setattr(bot, "get_chat_member", AsyncMock(
        side_effect=[SimpleNamespace(status="administrator", can_manage_topics=True), SimpleNamespace(status="creator")],
    ))
    monkeypatch.setattr(bot, "create_forum_topic", AsyncMock(
        side_effect=[SimpleNamespace(message_thread_id=i) for i in range(10, 10 + len(TOPICS))],
    ))
    monkeypatch.setattr(bot, "send_message", AsyncMock())
    await telegram.text("/start")
    await telegram.press("اتصال به گروه تلگرامی")
    await telegram.press("اتصال گروه")
    await telegram.text(str(group_id))
    assert "چک‌لیست پرداخت" in telegram.last.text
    assert [call.args for call in bot.create_forum_topic.await_args_list] == [(group_id, name) for name in TOPICS.values()]
    await telegram.text("/start")
    await telegram.press("⚙️ تنظیمات")
    await telegram.press("فعال‌کردن هشدارها")
    reports = telegram.dispatcher["group_reports"]
    await reports.deliver(bot)
    deliveries = bot.send_message.await_args_list
    assert len(deliveries) == 2
    assert all(call.args[0] == group_id and call.kwargs["message_thread_id"] == 14 for call in deliveries)
    assert "مدیر 101" in deliveries[1].args[1] and "هشدارهای پایش را روشن کرد" in deliveries[1].args[1]

    await telegram.text("/start")
    await telegram.press("اتصال به گروه تلگرامی")
    await telegram.press("قطع اتصال")
    await telegram.press("تأیید قطع اتصال")
    assert await reports.active_group() is None
    assert "اتصال گروه قطع شد" in telegram.last.text


@pytest.mark.asyncio
async def test_group_reports_persist_and_compute_midnight_totals_by_tariff(manager, monkeypatch):
    from datetime import timedelta
    from types import SimpleNamespace
    from unittest.mock import Mock

    from aiogram.exceptions import TelegramNetworkError
    from aiogram.methods import SendMessage

    from app.database.models import TelegramReportMessage
    from app.services.group_reports import GroupReports, REPORT_TIMEZONE, TOPICS
    from app.services.group_traffic import CounterSample

    panel_id = await seed(manager, draft())
    panel, _ = await manager.panel(panel_id)
    await PricingService(manager).edit(panel, 2, price=1800)
    panel, _ = await manager.panel(panel_id)
    group_id = -1001234567890
    bot = Mock(id=100, get_chat=AsyncMock(return_value=SimpleNamespace(type="supergroup", is_forum=True)),
               get_chat_member=AsyncMock(return_value=SimpleNamespace(status="creator")),
               create_forum_topic=AsyncMock(side_effect=[SimpleNamespace(message_thread_id=i) for i in range(1, 1 + len(TOPICS))]),
               send_message=AsyncMock())
    reports = GroupReports(manager)
    await reports.connect(bot, group_id, 101)
    async with manager.sessions.begin() as session:
        session.add(TelegramReportMessage(chat_id=group_id, topic="legacy_daily", body="Old decimal report"))
    midnight = datetime(2026, 12, 12, tzinfo=REPORT_TIMEZONE)
    counts = [CounterSample(panel, {"one": i * 1_000_000_000, "two": i * 2_000_000_000}) for i in range(9)]
    collect = AsyncMock(side_effect=([sample] for sample in counts))
    monkeypatch.setattr("app.services.group_reports.collect_samples", collect)
    for interval in range(9):
        moment = midnight + timedelta(hours=3 * interval)
        if interval == 5:
            reports = GroupReports(manager)
        await reports.sample(moment)
        await reports.sample(moment + timedelta(seconds=10))
        if interval < 8:
            await reports.deliver(bot)

    bot.send_message.side_effect = TelegramNetworkError(
        SendMessage(chat_id=group_id, text="example"), "temporary network error",
    )
    with pytest.raises(TelegramNetworkError):
        await reports.deliver(bot)
    bot.send_message.reset_mock(side_effect=True)
    await reports.deliver(bot)
    routed = {call.kwargs["message_thread_id"]: call.args[1] for call in bot.send_message.await_args_list}
    assert collect.await_count == 9
    assert "Old decimal report" not in repr(bot.send_message.await_args_list)
    assert "2.79 GB" in routed[1]
    assert routed[1].startswith("📊 گزارش ساعتی")
    assert "\n\n▸ مصرف پنل‌های ثنایی" in routed[1]
    assert "2026-12-12" in routed[2] and "22.35 GB" in routed[2] and "پوشش" not in routed[2]
    assert "میانگین ساعتی: 0.93 GB در ساعت" in routed[2]
    assert "26,822 تومان" in routed[2] and "40,233 تومان" in routed[2]
    assert "26,822 تومان" in routed[6] and "40,233 تومان" in routed[6] and "72,000" not in routed[6]
    assert list(TOPICS)[2] == "backup" and 3 not in routed
    bot.send_message.reset_mock()
    await reports.deliver(bot)
    bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_group_permission_and_partial_topic_creation_are_recoverable(manager):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from aiogram.exceptions import TelegramNetworkError
    from aiogram.methods import CreateForumTopic

    from app.services.group_reports import GroupReports, GroupSetupError, TOPICS

    chat_id = -1001234567890
    topics = [SimpleNamespace(message_thread_id=i) for i in range(1, 1 + len(TOPICS))]
    bot = Mock(id=100, get_chat=AsyncMock(return_value=SimpleNamespace(type="supergroup", is_forum=True)),
               get_chat_member=AsyncMock(return_value=SimpleNamespace(status="member")),
               create_forum_topic=AsyncMock())
    reports = GroupReports(manager)
    with pytest.raises(GroupSetupError):
        await reports.connect(bot, chat_id, 101)
    bot.create_forum_topic.assert_not_awaited()

    bot.get_chat_member.return_value = SimpleNamespace(status="creator")
    bot.create_forum_topic.side_effect = [
        topics[0], TelegramNetworkError(CreateForumTopic(chat_id=chat_id, name="test"), "offline"),
    ]
    with pytest.raises(TelegramNetworkError):
        await reports.connect(bot, chat_id, 101)
    assert await reports.active_group() is None
    bot.create_forum_topic.reset_mock()
    bot.create_forum_topic.side_effect = topics[1:]
    await GroupReports(manager).connect(bot, chat_id, 101)
    assert [call.args[1] for call in bot.create_forum_topic.await_args_list] == list(TOPICS.values())[1:]


@pytest.mark.asyncio
async def test_group_report_marks_reset_and_missed_intervals_as_incomplete(manager, monkeypatch):
    from datetime import timedelta
    from types import SimpleNamespace
    from unittest.mock import Mock

    from app.services.group_reports import GroupReports, REPORT_TIMEZONE, TOPICS
    from app.services.group_traffic import CounterSample

    panel_id = await seed(manager, draft())
    panel, _ = await manager.panel(panel_id)
    bot = Mock(id=100, get_chat=AsyncMock(return_value=SimpleNamespace(type="supergroup", is_forum=True)),
               get_chat_member=AsyncMock(return_value=SimpleNamespace(status="creator")),
               create_forum_topic=AsyncMock(side_effect=[SimpleNamespace(message_thread_id=i) for i in range(1, 1 + len(TOPICS))]),
               send_message=AsyncMock())
    reports = GroupReports(manager)
    await reports.connect(bot, -1001234567890, 101)
    start = datetime(2026, 12, 12, 15, tzinfo=REPORT_TIMEZONE)
    monkeypatch.setattr("app.services.group_reports.collect_samples", AsyncMock(side_effect=[
        [CounterSample(panel, {"first": 5_000_000_000, "second": 1_000_000_000})],
        [CounterSample(panel, {"first": 1_000_000_000, "second": 8_000_000_000})],
        [CounterSample(panel, {"first": 9_000_000_000, "second": 11_000_000_000})],
    ]))
    await reports.sample(start)
    await reports.sample(start + timedelta(hours=3))
    await reports.sample(start + timedelta(hours=10))
    await reports.deliver(bot)
    sent = bot.send_message.await_args_list
    assert any("شمارنده یا مجموعه" in call.args[1] for call in sent if call.kwargs["message_thread_id"] == 4)
    assert any("پوشش کامل: 0 از 8" in call.args[1] for call in sent if call.kwargs["message_thread_id"] == 2)


@pytest.mark.asyncio
async def test_group_samples_include_all_visible_sources_until_defaults_are_saved(manager, monkeypatch):
    from app.services.group_traffic import collect_samples

    now = datetime.now(UTC)
    outbounds = (OutboundTraffic("a", 1, 2, 3, now), OutboundTraffic("b", 3, 5, 8, now))
    admins = (PanelAdmin(1, "alpha"), PanelAdmin(2, "beta"))

    async def get_outbound_traffic(_adapter):
        return outbounds

    async def get_admins(_adapter):
        return AdminDirectory(admins, AdminScope.ALL)

    async def get_admin_traffic(_adapter, selected):
        return AdminTrafficReport(tuple(
            AdminTraffic(admin, admin.id * 10, admin.id * 100, now) for admin in admins if admin.id in selected
        ), (), AdminScope.ALL)

    monkeypatch.setattr(MockAdapter, "get_outbound_traffic", get_outbound_traffic, raising=False)
    monkeypatch.setattr(MockAdapter, "get_admins", get_admins, raising=False)
    monkeypatch.setattr(MockAdapter, "get_admin_traffic", get_admin_traffic, raising=False)
    first = draft()
    sanaei = await seed(manager, first)
    pasarguard = await seed(manager, replace(first, name="Pasarguard", connection=replace(
        first.connection, panel_type="pasarguard", panel_version="5.6.0", base_url="https://pasarguard.example/",
    )))
    result = {sample.panel.id: sample.counters for sample in await collect_samples(manager)}
    assert result[sanaei] == {"upload/a": 1, "download/a": 2, "upload/b": 3, "download/b": 5}
    assert result[pasarguard] == {"1": 10, "2": 20}

    traffic = TrafficService(manager)
    sanaei_panel, _ = await manager.panel(sanaei)
    pasarguard_panel, _ = await manager.panel(pasarguard)
    await traffic.save_outbound_defaults(await traffic.read_outbounds(sanaei_panel), frozenset({"b"}))
    await traffic.save_admin_defaults(await traffic.read_admins(pasarguard_panel), frozenset({1}))
    result = {sample.panel.id: sample.counters for sample in await collect_samples(manager)}
    assert result[sanaei] == {"upload/b": 3, "download/b": 5}
    assert result[pasarguard] == {"1": 10}


@pytest.mark.asyncio
async def test_tag_assignment_and_cost_select_only_the_panels_in_the_tag(telegram, manager):
    from app.services.panel_tags import PanelTags

    await telegram.text("/start")
    await telegram.press("مدیریت تگ‌ها")
    await telegram.press("افزودن تگ")
    await telegram.text("تهران")
    assert "تهران" in telegram.last.text
    tag = (await PanelTags(manager.sessions).list())[0]
    tagged = await seed(manager, replace(draft("Tehran A"), tag_id=tag.id))
    await seed(manager, draft("Another location", "https://other.example/"))
    await telegram.text("/start")
    await telegram.press("🖥 مدیریت پنل‌ها")
    await telegram.press("📋 Tehran A")
    assert "تگ: تهران" in telegram.last.text
    untagged = await seed(manager, draft("Tehran B", "https://other-tehran.example/"))
    await telegram.text("/start")
    await telegram.press("🖥 مدیریت پنل‌ها")
    await telegram.press("📋 Tehran B")
    await telegram.press("✏️ ویرایش")
    await telegram.press("تگ سرور")
    await telegram.press("تهران")
    await telegram.press("بررسی و ادامه")
    await telegram.press("✅ تأیید و ذخیره")
    assert {panel.id for panel in await manager.list_panels(tag_id=tag.id)} == {tagged, untagged}
    await telegram.text("/start")
    await telegram.press("💰 محاسبه هزینه مصرف")
    await telegram.press("محاسبه هزینه بر اساس تگ")
    await telegram.press("تهران")
    await telegram.press("استفاده از پیش‌فرض همهٔ پنل‌ها")
    assert "تگ «تهران»" in telegram.last.text
    assert "2 پنل" in telegram.last.text


@pytest.mark.asyncio
async def test_pasarguard_tags_are_selected_per_admin_and_filter_cost_report(telegram, manager, monkeypatch):
    from app.services.panel_tags import PanelTags

    now = datetime.now(UTC)
    admins = tuple(PanelAdmin(index, name) for index, name in enumerate(("Alice", "Bob", "Carol"), 1))
    seen = []

    async def get_admin_traffic(_adapter, ids):
        seen.append(ids)
        return AdminTrafficReport(tuple(
            AdminTraffic(admin, admin.id << 30, None, now) for admin in admins if admin.id in ids
        ), (), AdminScope.ALL)

    monkeypatch.setattr(MockAdapter, "get_admins", AsyncMock(return_value=AdminDirectory(admins, AdminScope.ALL)), raising=False)
    monkeypatch.setattr(MockAdapter, "get_admin_traffic", get_admin_traffic, raising=False)
    tags = PanelTags(manager.sessions)
    first, second = await tags.add("Group A"), await tags.add("Group B")
    value = draft("PasarGuard")
    panel_id = await seed(manager, replace(value, tag_id=first.id, connection=replace(
        value.connection, panel_type="pasarguard", panel_version="5.6.0",
    )))
    assert not await tags.members(first.id)

    await telegram.text("/start")
    await telegram.press("🖥 مدیریت پنل‌ها")
    await telegram.press("📋 PasarGuard")
    assert "تگ: Group A" not in telegram.last.text
    await telegram.press("تگ ادمین‌ها")
    for name, tag in (("Alice", "Group A"), ("Bob", "Group B"), ("Carol", "Group A")):
        await telegram.press(f"{name} · بدون تگ")
        await telegram.press(tag)
        assert "تگ ادمین ذخیره شد" in telegram.last.text
        await telegram.press("↩️ ادمین‌ها")
    assert {admin: tag.id for admin, tag in (await tags.admin_tags(panel_id)).items()} == {
        1: first.id, 2: second.id, 3: first.id,
    }

    await telegram.press("Bob · Group B")
    await telegram.press("بدون تگ")
    assert not await tags.members(second.id)

    await telegram.text("/start")
    await telegram.press("💰 محاسبه هزینه مصرف")
    await telegram.press("محاسبه هزینه بر اساس تگ")
    await telegram.press("Group A")
    await telegram.press("استفاده از ادمین‌های همین تگ")
    assert "ادمین‌های پاسارگارد با این تگ: 2" in telegram.last.text
    await telegram.press("✅ دریافت گزارش")
    assert seen == [(1, 3)]
    await telegram.press("تعرفه اول | 1,200 تومان / GB")
    assert "4.00 GB" in telegram.last.text
    assert "4,800 تومان" in telegram.last.text


@pytest.mark.asyncio
@pytest.mark.parametrize("retagged", [False, True])
async def test_tag_payment_resets_only_tagged_pasarguard_admins(manager, monkeypatch, retagged):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from app.database.models import TelegramReportGroup
    from app.services.group_reports import GroupReports, TOPICS
    from app.services.panel_tags import PanelTags
    from app.services.payments import PaymentError, PaymentService
    from app.services.pricing import PanelConsumption, PricingInput, price_report

    now = datetime.now(UTC)
    tags = PanelTags(manager.sessions)
    first, second = await tags.add("Group A"), await tags.add("Group B")
    value = draft("PasarGuard")
    panel_id = await seed(manager, replace(value, connection=replace(
        value.connection, panel_type="pasarguard", panel_version="5.6.0",
    )))
    for admin_id, tag in ((1, first), (2, second), (3, first)):
        panel, _ = await manager.panel(panel_id)
        await tags.set_admin_tag(panel, admin_id, tag.id)
    panel, _ = await manager.panel(panel_id)

    counters = {"1": 1 << 30, "3": 3 << 30}
    traffic = AsyncMock(return_value=AdminTrafficReport(tuple(
        AdminTraffic(PanelAdmin(int(admin_id), name), counters[admin_id], None, now)
        for admin_id, name in (("1", "Alice"), ("3", "Carol"))
    ), (), AdminScope.ALL))
    reset = AsyncMock()
    monkeypatch.setattr(MockAdapter, "get_admin_traffic", traffic, raising=False)
    monkeypatch.setattr(MockAdapter, "reset_payment_counter", reset, raising=False)

    chat_id = -1001234567890
    topics = dict(zip(TOPICS, range(1, len(TOPICS) + 1), strict=True))
    async with manager.sessions.begin() as session:
        session.add(TelegramReportGroup(chat_id=chat_id, active=True, topics=topics, checkpoint={}))
    bot = Mock(id=100, get_chat=AsyncMock(return_value=SimpleNamespace(type="supergroup", is_forum=True)),
               get_chat_member=AsyncMock(return_value=SimpleNamespace(status="creator")),
               me=AsyncMock(return_value=SimpleNamespace(username="panel_test_bot")),
               send_document=AsyncMock(), send_message=AsyncMock())
    source = PricingInput((PanelConsumption(
        panel, sum(counters.values()), True, counters=counters, admin_names={"1": "Alice", "3": "Carol"},
    ),), now, first.id, first.name)
    quote = price_report(await PricingService(manager).rates_for(source.readings), 1)
    payments = PaymentService(manager, GroupReports(manager))
    payment_id = await payments.publish(bot, 101, source, quote)
    body = bot.send_message.call_args.args[1]
    assert "Alice — 1.00 GB — 1,200 تومان" in body
    assert "Carol — 3.00 GB — 3,600 تومان" in body
    assert "مجموع تعرفهٔ 1 — 4,800 تومان" in body

    if retagged:
        await tags.set_admin_tag(panel, 3, second.id)
        with pytest.raises(PaymentError, match="ادمین‌های این تگ تغییر کرده‌اند"):
            await payments.execute(bot, 101, payment_id)
        traffic.assert_not_awaited()
        reset.assert_not_awaited()
    else:
        await payments.execute(bot, 101, payment_id)
        traffic.assert_awaited_once_with((1, 3))
        assert [call.args for call in reset.await_args_list] == [("1",), ("3",)]
    bot.send_document.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("backup_fails", [False, True])
async def test_payment_backs_up_before_reset_and_never_resets_unselected_sources(manager, monkeypatch, backup_fails):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from app.database.models import TelegramReportGroup
    from app.services.group_reports import GroupReports, TOPICS
    from app.services.payments import PaymentError, PaymentService
    from app.services.pricing import PanelConsumption, PricingInput, price_report

    now = datetime.now(UTC)
    first = draft("Sanaei")
    sanaei = await seed(manager, first)
    pg = await seed(manager, replace(first, name="PasarGuard", connection=replace(
        first.connection, panel_type="pasarguard", panel_version="5.6.0", base_url="https://pasarguard.example/",
    )))
    p1, _ = await manager.panel(sanaei)
    p2, _ = await manager.panel(pg)
    outbounds = (OutboundTraffic("chosen", 2**29, 2**29, 2**30, now), OutboundTraffic("untouched", 3, 5, 8, now))
    events = []

    async def send_backup(*args, **kwargs):
        events.append(("backup", kwargs["message_thread_id"]))
        if backup_fails:
            raise OSError("offline")

    async def send_message(_chat, text, **kwargs):
        events.append(("message", kwargs["message_thread_id"], text))

    async def reset(adapter, identifier):
        events.append(("reset", adapter.base_url, identifier))

    monkeypatch.setattr(MockAdapter, "download_backup", AsyncMock(return_value=(b"backup", "db")), raising=False)
    monkeypatch.setattr(MockAdapter, "get_outbound_traffic", AsyncMock(return_value=outbounds), raising=False)
    monkeypatch.setattr(MockAdapter, "get_admin_traffic", AsyncMock(return_value=AdminTrafficReport(
        (AdminTraffic(PanelAdmin(2, "admin"), 2**31, 100 * 2**30, now),), (), AdminScope.ALL,
    )), raising=False)
    monkeypatch.setattr(MockAdapter, "reset_payment_counter", reset, raising=False)

    chat_id = -1001234567890
    topics = dict(zip(TOPICS, range(1, len(TOPICS) + 1), strict=True))
    async with manager.sessions.begin() as session:
        session.add(TelegramReportGroup(chat_id=chat_id, active=True, topics=topics, checkpoint={}))
    bot = Mock(id=100, get_chat=AsyncMock(return_value=SimpleNamespace(type="supergroup", is_forum=True)),
               get_chat_member=AsyncMock(return_value=SimpleNamespace(status="creator")),
               me=AsyncMock(return_value=SimpleNamespace(username="panel_test_bot")),
               send_document=AsyncMock(side_effect=send_backup), send_message=AsyncMock(side_effect=send_message))
    payments = PaymentService(manager, GroupReports(manager))
    source = PricingInput((
        PanelConsumption(p1, 2**30, True, counters={"chosen": 2**30}),
        PanelConsumption(p2, 2**31, True, counters={"2": 2**31}),
    ), now)
    quote = price_report(await PricingService(manager).rates_for(source.readings), 1)
    payment_id = await payments.publish(bot, 101, source, quote)
    assert "1.00 GB — 1,200 تومان" in events[0][2]
    assert "2.00 GB — 2,400 تومان" in events[0][2]
    assert "مجموع تعرفهٔ 1 — 3,600 تومان" in events[0][2]
    with pytest.raises(PaymentError):
        await payments.execute(bot, 202, payment_id)
    if backup_fails:
        with pytest.raises(PaymentError):
            await payments.execute(bot, 101, payment_id)
        assert not any(event[0] == "reset" for event in events)
        assert (await payments.get(payment_id)).status == "failed"
    else:
        await payments.execute(bot, 101, payment_id)
        assert [event[0] for event in events] == ["message", "backup", "message", "reset", "reset", "message"]
        assert events[1] == ("backup", topics["backup"])
        assert events[2][1] == topics["payments"]
        assert "مجموع تعرفهٔ 1 — 3,600 تومان" in events[2][2]
        assert events[3:5] == [
            ("reset", p1.base_url, "chosen"), ("reset", p2.base_url, "2"),
        ]
        assert (await payments.get(payment_id)).progress["completed"] == [[sanaei, "chosen"], [pg, "2"]]
    with pytest.raises(PaymentError):
        await payments.execute(bot, 101, payment_id)


@pytest.mark.asyncio
async def test_payment_deep_link_routes_to_private_confirmation_only_for_creator(telegram, manager):
    from app.database.models import Payment

    payment_id = "a" * 24
    async with manager.sessions.begin() as session:
        session.add(Payment(id=payment_id, actor_id=101, chat_id=-1001234567890, status="pending",
                            payload={"rows": [{}]}, progress={}))
    await telegram.text(f"/start pay_{payment_id}")
    assert "قابل بازگشت نیست" in telegram.last.text
    assert telegram.button("تأیید پرداخت و ریست") == f"pay:{payment_id}"
    await telegram.text("/start pay_" + "b" * 24)
    assert "معتبر نیست" in telegram.last.text


@pytest.mark.asyncio
async def test_typed_replies_continue_at_bottom_and_clear_previous_keyboard(telegram):
    await telegram.text("/start")
    await telegram.press("➕ افزودن پنل")
    await telegram.press("ثنایی نسخهٔ ۲")
    for value in ("https://panel.example/", "admin", "example-password", "Panel name"):
        previous_screen = telegram.screen
        previous_event = len(telegram.events)
        await telegram.text(value)
        events = telegram.events[previous_event:]
        assert isinstance(telegram.last, SendMessage)
        assert telegram.screen > previous_screen
        cleared = [method.message_id for method in events if isinstance(method, EditMessageReplyMarkup)]
        assert cleared == [previous_screen]


@pytest.mark.asyncio
async def test_connectivity_errors_only_report_api_incompatibility_for_protocol_failures(manager, monkeypatch):
    from app.panels.base import PanelProtocolError, PanelTimeout

    connection = draft().connection
    errors = [PanelProtocolError("unexpected response"), PanelTimeout("timed out"),
              AuthenticationFailed("wrong password")]

    async def authenticate(*args, **kwargs):
        raise errors.pop(0)

    monkeypatch.setattr(MockAdapter, "authenticate", authenticate)
    results = [await manager.check(connection) for _ in range(3)]
    assert "نسخهٔ انتخاب‌شدهٔ پنل سازگار نیست" in results[0].error
    assert [result.error for result in results[1:]] == ["timed out", "wrong password"]


@pytest.mark.asyncio
async def test_midnight_daily_topic_lists_active_pasarguard_admins_and_whole_panel(manager, monkeypatch):
    from datetime import timedelta
    from types import SimpleNamespace
    from unittest.mock import Mock

    from app.database.models import TelegramReportGroup
    from app.services.group_reports import GroupReports, REPORT_TIMEZONE, TOPICS
    from app.services.group_traffic import AdminCounter, CounterSample

    original = draft("PasarGuard")
    panel_id = await seed(manager, replace(original, connection=replace(
        original.connection, panel_type="pasarguard", panel_version="5.6.0",
    )))
    panel, _ = await manager.panel(panel_id)
    now = datetime(2026, 12, 12, tzinfo=REPORT_TIMEZONE)
    chat_id = -1001234567890
    topics = dict(zip(TOPICS, range(1, len(TOPICS) + 1), strict=True))
    async with manager.sessions.begin() as session:
        session.add(TelegramReportGroup(chat_id=chat_id, active=True, topics=topics, checkpoint={}))
    bot = Mock(send_message=AsyncMock())
    reports = GroupReports(manager)
    samples = [
        CounterSample(
            panel, {"1": 0 if i >= 4 else i * 2**30}, admins={
                "1": AdminCounter("Alice", "active", i * 2**30, True),
                "2": AdminCounter("Bob", "active", i * 2 * 2**30, True),
                "3": AdminCounter("Inactive", "disabled", i * 3 * 2**30, True),
            }, scope=AdminScope.ALL,
        )
        for i in range(9)
    ]
    monkeypatch.setattr("app.services.group_reports.collect_samples", AsyncMock(side_effect=([row] for row in samples)))
    for index in range(9):
        if index == 5:
            reports = GroupReports(manager)
        await reports.sample(now + index * timedelta(hours=3))
    await reports.deliver(bot)
    messages = [call.args[1] for call in bot.send_message.await_args_list if call.kwargs["message_thread_id"] == topics["daily"]]
    report = next(text for text in messages if "بازهٔ تهران • 2026-12-12 00:00" in text)
    assert "جمع کل پنل پاسارگارد" in report
    assert "مصرف روز: 48.00 GB" in report and "میانگین ساعتی: 2.00 GB" in report and "57,600 تومان" in report
    assert "ادمین‌های فعال: 2 • ادمین‌های قابل مشاهده: 3" in report
    assert "Alice\n📦 مصرف روز: 8.00 GB" in report and "9,600 تومان" in report
    assert "Bob\n📦 مصرف روز: 16.00 GB" in report and "19,200 تومان" in report
    assert "Inactive" not in report and "پوشش کامل:" not in report


@pytest.mark.asyncio
async def test_hourly_report_interval_can_be_changed_from_bot_settings(telegram, manager):
    await telegram.text("/start")
    await telegram.press("⚙️ تنظیمات")
    assert "فاصلهٔ گزارش ساعتی گروه: 3 ساعت" in telegram.last.text
    for value in ("۰", "۲۵"):
        if value == "۰":
            await telegram.press("تغییر فاصلهٔ گزارش ساعتی")
        await telegram.text(value)
        assert "بین ۱ و ۲۴" in telegram.last.text
    await telegram.text("۲۴")
    assert "فاصلهٔ گزارش ساعتی گروه: 24 ساعت" in telegram.last.text
    await telegram.press("تغییر فاصلهٔ گزارش ساعتی")
    await telegram.text("۱")
    assert "فاصلهٔ گزارش ساعتی گروه: 1 ساعت" in telegram.last.text
    from app.services.group_reports import GroupReports

    assert await GroupReports(manager).hourly_report_hours() == 1


@pytest.mark.asyncio
async def test_pasarguard_hourly_details_follow_five_hour_schedule_across_midnight(manager, monkeypatch):
    from datetime import timedelta
    from unittest.mock import Mock

    from app.config import Settings
    from app.database.models import TelegramReportGroup
    from app.services.group_reports import GroupReports, REPORT_TIMEZONE, TOPICS
    from app.services.group_traffic import AdminCounter, CounterSample
    from app.services.monitoring_settings import MonitoringSettings

    original = draft("PasarGuard")
    panel_id = await seed(manager, replace(original, connection=replace(
        original.connection, panel_type="pasarguard", panel_version="5.6.0",
    )))
    panel, _ = await manager.panel(panel_id)
    settings = MonitoringSettings(manager.sessions, Settings(_env_file=None))
    await settings.update(hourly_report_hours=5)
    chat_id = -1001234567890
    topics = dict(zip(TOPICS, range(1, len(TOPICS) + 1), strict=True))
    async with manager.sessions.begin() as session:
        session.add(TelegramReportGroup(chat_id=chat_id, active=True, topics=topics, checkpoint={}))
    bot = Mock(send_message=AsyncMock())
    reports = GroupReports(manager)
    samples = [
        CounterSample(
            panel, {"1": 0}, admins={
                "1": AdminCounter("Alice", "active", i * 2**30, True),
                "2": AdminCounter("Bob", "disabled", i * 2 * 2**30, True),
            }, scope=AdminScope.ALL,
        )
        for i in (0, 4, 5)
    ]
    collect = AsyncMock(side_effect=([row] for row in samples))
    monkeypatch.setattr("app.services.group_reports.collect_samples", collect)
    start = datetime(2026, 1, 1, 20, tzinfo=REPORT_TIMEZONE)
    await reports.sample(start)
    await reports.deliver(bot)
    bot.send_message.reset_mock()

    await reports.sample(start + timedelta(hours=4))
    await reports.deliver(bot)
    midnight_topics = {call.kwargs["message_thread_id"] for call in bot.send_message.await_args_list}
    assert midnight_topics == {topics["daily"], topics["finance"]}
    bot.send_message.reset_mock()

    reports = GroupReports(manager)
    await reports.sample(start + timedelta(hours=5))
    await reports.sample(start + timedelta(hours=5, seconds=10))
    await reports.deliver(bot)
    bot.send_message.assert_awaited_once()
    assert bot.send_message.call_args.kwargs["message_thread_id"] == topics["hourly"]
    body = bot.send_message.call_args.args[1]
    assert "5 ساعت" in body and "20:00 تا 2026-01-02 01:00" in body
    assert "مجموع مصرف پنل پاسارگارد: 15.00 GB" in body
    assert "Alice — 5.00 GB" in body and "Bob — 10.00 GB" in body
    assert collect.await_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("backup_fails", [False, True])
async def test_automatic_schedule_bills_period_bytes_resets_exact_sources_and_rolls_up_tags(manager, monkeypatch, backup_fails):
    from datetime import timedelta
    from types import SimpleNamespace
    from unittest.mock import Mock

    from app.database.models import AutomaticRun, PaymentChecklist, TelegramReportGroup
    from app.services.accounting_calendar import TEHRAN, accounting_time
    from app.services.automatic_accounting import AutomaticAccounting
    from app.services.group_reports import GroupReports, TOPICS
    from app.services.panel_tags import PanelTags
    from app.services.payments import PaymentService

    moment = [datetime(2026, 12, 11, 23, 0, tzinfo=TEHRAN)]
    monkeypatch.setattr("app.services.automatic_accounting.utc_now", lambda: moment[0])
    monkeypatch.setattr("app.services.payments.utc_now", lambda: moment[0])
    tag = await PanelTags(manager.sessions).add("همکاران")
    first = replace(draft("Sanaei"), tag_id=tag.id)
    sanaei = await seed(manager, first)
    pg = await seed(manager, replace(first, name="PasarGuard", connection=replace(
        first.connection, panel_type="pasarguard", panel_version="5.6.0", base_url="https://pasarguard.example/",
    )))
    pg_panel, _ = await manager.panel(pg)
    await PanelTags(manager.sessions).set_admin_tag(pg_panel, 2, tag.id)
    await seed(manager, replace(first, name="Without schedule", connection=replace(
        first.connection, base_url="https://unscheduled.example/",
    )))
    values = {"proxy": 2 << 30, "direct": 3 << 30, "2": 1 << 30}
    events = []

    async def outbounds(_adapter):
        return tuple(OutboundTraffic(tag, values[tag], 0, values[tag], moment[0]) for tag in ("proxy", "direct"))

    async def admin_traffic(_adapter, ids):
        assert tuple(ids) == (2,)
        return AdminTrafficReport((AdminTraffic(PanelAdmin(2, "chosen"), values["2"], None, moment[0]),),
                                  (), AdminScope.ALL)

    async def send_backup(*args, **kwargs):
        events.append("backup")
        if backup_fails:
            raise OSError("test upload failure")

    async def reset(_adapter, name):
        events.append(name)
        values[name] = 0

    monkeypatch.setattr(MockAdapter, "download_backup", AsyncMock(return_value=(b"backup", "db")), raising=False)
    monkeypatch.setattr(MockAdapter, "get_outbound_traffic", outbounds, raising=False)
    monkeypatch.setattr(MockAdapter, "get_admin_traffic", admin_traffic, raising=False)
    monkeypatch.setattr(MockAdapter, "reset_payment_counter", reset, raising=False)
    chat_id = -1001234567890
    topics = dict(zip(TOPICS, range(1, len(TOPICS) + 1), strict=True))
    async with manager.sessions.begin() as session:
        session.add(TelegramReportGroup(chat_id=chat_id, active=True, topics=topics, checkpoint={}))
    bot = Mock(id=100, get_chat=AsyncMock(return_value=SimpleNamespace(type="supergroup", is_forum=True)),
               get_chat_member=AsyncMock(return_value=SimpleNamespace(status="creator")),
               send_document=AsyncMock(side_effect=send_backup),
               send_message=AsyncMock(return_value=SimpleNamespace(message_id=909)))
    groups = GroupReports(manager)
    monkeypatch.setattr(groups, "sample", AsyncMock())
    service = AutomaticAccounting(manager, groups, PaymentService(manager, groups), frozenset({101}))
    await service.create(bot, 101, sanaei, "*", "daily", None, 1)
    await service.create(bot, 101, pg, "2", "weekly", None, 1)
    values.update(proxy=4 << 30, direct=5 << 30, **{"2": 4 << 30})
    moment[0] += timedelta(hours=1)
    await service.tick(bot)
    await service.tick(bot)
    await groups.deliver(bot)
    text = "\n".join(call.args[1] for call in bot.send_message.await_args_list
                     if call.kwargs["message_thread_id"] == topics["automatic"])
    checklist = [call for call in bot.send_message.await_args_list
                 if call.kwargs["message_thread_id"] == topics["checklist"]]
    assert "جمع تگ «همکاران»" in text and "ادمین 2" in text
    assert "PasarGuard" in text and "Sanaei" in text
    async with manager.sessions() as session:
        runs = list(await session.scalars(select(AutomaticRun).order_by(AutomaticRun.id)))
        assert len(runs) == 2 and all(run.reported for run in runs)
        entries = list(await session.scalars(select(PaymentChecklist)))
    if backup_fails:
        assert not checklist and not entries
        assert events == ["backup", "2"]
        assert [run.status for run in runs] == ["paused", "complete"]
        assert "جمع فقط شامل دوره‌های تکمیل‌شده است" in text
        assert "3,600 تومان" in text and values["proxy"] == 4 << 30
    else:
        (entry,), (post,) = entries, checklist
        assert entry.tag_id == tag.id and entry.message_id == 909 and entry.paid_at is None
        assert "8,400 تومان" in post.args[1] and "آیا پرداخت شد؟" in post.args[1]
        assert accounting_time(moment[0]) in post.args[1]
        assert "Sanaei" not in post.args[1] and "PasarGuard" not in post.args[1]
        assert post.kwargs["reply_markup"].inline_keyboard[0][0].callback_data == f"pcheck:{entry.id}"
        assert events == ["backup", "proxy", "direct", "2"]
        assert [run.status for run in runs] == ["complete", "complete"]
        assert "جمع مصرف: 7.00 GB\nجمع هزینه: 8,400 تومان" in text
        values.update(proxy=1 << 30, direct=2 << 30)
        moment[0] += timedelta(days=1)
        await service.tick(bot)
        assert events[-3:] == ["backup", "proxy", "direct"]
        async with manager.sessions() as session:
            entries = list(await session.scalars(select(PaymentChecklist).order_by(PaymentChecklist.due_at)))
            assert len(entries) == 2 and entries[1].due_at == moment[0]
            assert "3,600 تومان" in entries[1].body


@pytest.mark.asyncio
async def test_payment_checklist_group_member_can_confirm_once_from_its_own_message(telegram, manager, monkeypatch):
    from types import SimpleNamespace

    from aiogram.methods import AnswerCallbackQuery

    from app.database.models import PaymentChecklist, TelegramReportGroup
    from app.keyboards.payment_checklist import ChecklistAction
    from app.services.group_reports import TOPICS, enqueue_checklist

    chat_id = -1001234567890
    due_at = datetime(2026, 12, 12, tzinfo=UTC)
    topics = dict(zip(TOPICS, range(1, len(TOPICS) + 1), strict=True))
    thread_id = topics.pop("checklist")
    async with manager.sessions.begin() as session:
        session.add(TelegramReportGroup(chat_id=chat_id, active=True, topics=topics, checkpoint={}))
        await session.flush()
        await enqueue_checklist(session, chat_id, 1, due_at, "تگ تهران · 1,200 تومان")
        await enqueue_checklist(session, chat_id, 1, due_at, "این پیام نباید تکرار شود")

    bot = telegram.bot
    monkeypatch.setattr(bot, "create_forum_topic", AsyncMock(return_value=SimpleNamespace(message_thread_id=thread_id)))
    monkeypatch.setattr(bot, "send_message", AsyncMock(return_value=SimpleNamespace(message_id=909)))
    monkeypatch.setattr(bot, "get_chat_member", AsyncMock(side_effect=lambda _, actor: SimpleNamespace(
        status="left" if actor == 404 else "member",
    )))
    reports = telegram.dispatcher["group_reports"]
    await reports.deliver(bot)
    bot.create_forum_topic.assert_awaited_once_with(chat_id, "چک لیست پرداختی ها")
    bot.send_message.assert_awaited_once()
    async with manager.sessions() as session:
        (entry,) = list(await session.scalars(select(PaymentChecklist)))
        entry_id = entry.id
        assert entry.message_id == 909 and entry.paid_by is None

    action = ChecklistAction(entry=entry_id).pack()

    async def press(actor, *, chat=chat_id, thread=thread_id, message_id=909, data=action):
        await telegram._feed(callback_query={
            "id": f"check-{telegram.update_id}",
            "chat_instance": "checklist-group",
            "from": {"id": actor, "first_name": "Member", "is_bot": False},
            "data": data,
            "message": {
                **telegram.message(message_id, "Original checklist", sender=telegram.sender),
                "chat": {"id": chat, "type": "supergroup", "is_forum": True},
                "message_thread_id": thread, "is_topic_message": True,
            },
        })

    await press(101, data="pn:detail:1")
    assert not telegram.events
    await press(202, chat=-1001234567891)
    await press(202, thread=thread_id - 1)
    bot.get_chat_member.assert_not_awaited()
    await press(404)
    await press(202, message_id=910)
    assert not any(isinstance(method, EditMessageText) for method in telegram.events)
    assert all(method.show_alert for method in telegram.events if isinstance(method, AnswerCallbackQuery))

    await press(202)
    assert telegram.last.message_id == 909
    assert "پرداخت شد" in telegram.last.text and telegram.last.reply_markup is None
    async with manager.sessions() as session:
        paid = await session.get(PaymentChecklist, entry_id)
        assert paid.paid_by == 202 and paid.paid_at is not None
        first_payment = paid.paid_at
    await press(303)
    async with manager.sessions() as session:
        paid = await session.get(PaymentChecklist, entry_id)
        assert (paid.paid_by, paid.paid_at) == (202, first_payment)


@pytest.mark.asyncio
async def test_custom_automatic_schedule_requires_confirmation_and_arms_on_full_hour(telegram, manager, monkeypatch):
    from datetime import timedelta
    from types import SimpleNamespace

    from app.database.models import AutomaticRun, TelegramReportGroup
    from app.services.accounting_calendar import TEHRAN
    from app.services.group_reports import TOPICS

    moment = [datetime(2026, 12, 12, 8, 41, tzinfo=TEHRAN)]
    monkeypatch.setattr("app.services.automatic_accounting.utc_now", lambda: moment[0])
    now = datetime.now(UTC)
    await seed(manager, draft("Saved panel"))
    monkeypatch.setattr(MockAdapter, "get_outbound_traffic", AsyncMock(return_value=(
        OutboundTraffic("proxy", 4 << 30, 0, 4 << 30, now),
    )), raising=False)
    reset = AsyncMock()
    monkeypatch.setattr(MockAdapter, "reset_payment_counter", reset, raising=False)

    chat_id = -1001234567890
    topics = dict(zip(TOPICS, range(1, len(TOPICS) + 1), strict=True))
    async with manager.sessions.begin() as session:
        session.add(TelegramReportGroup(chat_id=chat_id, active=True, topics=topics, checkpoint={}))
    bot = telegram.bot
    monkeypatch.setattr(bot, "get_chat", AsyncMock(return_value=SimpleNamespace(type="supergroup", is_forum=True)))
    monkeypatch.setattr(bot, "get_chat_member", AsyncMock(return_value=SimpleNamespace(status="creator")))

    account = telegram.dispatcher["automatic_accounting"]
    await telegram.text("/start")
    await telegram.press("محاسبه اتوماتیک")
    await telegram.press("افزودن برنامه")
    await telegram.press("Saved panel")
    await telegram.press("تنظیم دلخواه")
    await telegram.text("۱۰۰۱")
    assert "از ۱ تا ۱۰۰۰" in telegram.last.text
    await telegram.text("۱")
    awaits = await account.list()
    assert awaits == []
    await telegram.press("تعرفه اول · 1,200 تومان / GB")
    assert "همهٔ اوت‌باندها" in telegram.last.text
    await telegram.press("تأیید و فعال‌سازی ریست خودکار")
    (schedule,) = await account.list()
    assert schedule.status == "arming" and schedule.due_at == datetime(2026, 12, 12, 9, tzinfo=TEHRAN)
    moment[0] = datetime(2026, 12, 12, 9, tzinfo=TEHRAN)
    await account.tick(bot)
    (schedule,) = await account.list()
    assert schedule.status == "active" and schedule.period_start == moment[0]
    assert schedule.due_at == moment[0] + timedelta(hours=1)
    assert schedule.baseline == {"proxy": 4 << 30}
    reset.assert_not_awaited()

    moment[0] += timedelta(hours=1, minutes=3)
    await account.tick(bot)
    assert await account.list() == []
    async with manager.sessions() as session:
        run = await session.scalar(select(AutomaticRun))
        assert run.status == "paused"
        assert "زمان مقرر" in run.result["error"]
    reset.assert_not_awaited()
